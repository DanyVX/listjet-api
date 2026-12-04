"""
jobs.py — Supabase-backed job queue client for the generation worker.

WHY
---
Generation used to run inside the HTTP request, bounded by Vercel's 300s
function ceiling. That ceiling is not ours to raise, and the product sells
runs of hundreds of items that legitimately take longer. Moving generation
behind a queue removes the ceiling entirely and lets a customer close the
tab without killing their run.

This module is only the DATA layer — claiming, heartbeating, finishing. The
run loop lives in server.py where the subprocess plumbing and concurrency
guards already are.

Uses the same blocking `requests` + service-role REST pattern as dedupe.py,
so there's one way Supabase is talked to from Python rather than two. Every
call here is therefore BLOCKING and must be dispatched via asyncio.to_thread
from the event loop — see server.py's worker. Failing to do that would stall
the whole FastAPI process on every poll tick.
"""

from __future__ import annotations

import os
from typing import Any, Optional

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")

_TABLE = "generation_jobs"
_REST_URL = f"{SUPABASE_URL}/rest/v1/{_TABLE}"
_RPC_URL = f"{SUPABASE_URL}/rest/v1/rpc"

_HEADERS = {
    "apikey": SUPABASE_SERVICE_ROLE_KEY,
    "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    "Content-Type": "application/json",
}

configured = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)


def _warn_unconfigured() -> None:
    print(
        "  [JOBS] WARNING: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set — "
        "the generation worker is disabled. Queued jobs will never run."
    )


def claim_job() -> Optional[dict]:
    """
    Atomically claim the oldest queued job, flipping it to 'running'.

    Delegates to the claim_generation_job() SQL function, which uses
    FOR UPDATE SKIP LOCKED. Doing this as a SELECT-then-UPDATE from here
    would race: two poll ticks that overlap would both claim the same job
    and run it twice, double-spending eBay quota and producing duplicate
    listings. Returns None when the queue is empty.
    """
    if not configured:
        return None
    try:
        resp = requests.post(f"{_RPC_URL}/claim_generation_job", headers=_HEADERS, json={}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [JOBS] WARNING: claim failed ({exc})")
        return None

    # The function returns a single row (or null). PostgREST may hand that
    # back bare or wrapped in a list depending on the call shape.
    if isinstance(data, list):
        data = data[0] if data else None
    if not data or not data.get("id"):
        return None
    return data


def heartbeat(job_id: str) -> None:
    """
    Mark the job as still alive.

    Without this a worker killed mid-run (Render restart, deploy, OOM)
    leaves the row stuck in 'running' forever: the customer watches a
    spinner that will never resolve and their reserved quota is never
    returned. reap_stale_generation_jobs() keys off this timestamp.
    """
    _patch(job_id, {"heartbeat_at": "now()"})


def is_cancel_requested(job_id: str) -> bool:
    """Re-read the cancel flag the web cancel route sets on a running job."""
    if not configured:
        return False
    try:
        resp = requests.get(
            _REST_URL,
            headers=_HEADERS,
            params={"id": f"eq.{job_id}", "select": "cancel_requested,progress"},
            timeout=10,
        )
        resp.raise_for_status()
        rows = resp.json()
    except (requests.RequestException, ValueError):
        # Never let a transient read failure cancel a run that's working.
        return False
    if not rows:
        return False
    progress = rows[0].get("progress") or {}
    return rows[0].get("cancel_requested") is True or progress.get("cancel_requested") is True


def update_progress(job_id: str, progress: dict) -> None:
    """
    Write the latest pipeline event for the polling UI.

    Callers throttle this (see server.py) — the pipeline emits an event per
    item, and a 500-item run writing 500 times would be pure noise against a
    UI that polls every 2s.
    """
    _patch(job_id, {"progress": progress, "heartbeat_at": "now()"})


def finish(
    job_id: str,
    status: str,
    result: Optional[dict] = None,
    error: Optional[str] = None,
    run_id: Optional[str] = None,
    error_code: Optional[str] = None,
) -> None:
    """Terminal state. status is one of succeeded|failed|canceled."""
    patch: dict[str, Any] = {"status": status, "finished_at": "now()"}
    if result is not None:
        patch["result"] = result
    if error is not None:
        # Postgres text columns reject NUL bytes, and a truncated traceback
        # is more useful in the UI than a wall of text.
        patch["error"] = error.replace("\x00", "")[:2000]
    if error_code is not None:
        patch["error_code"] = error_code
    if run_id is not None:
        patch["run_id"] = run_id
    _patch(job_id, patch)


def reap_stale(stale_seconds: int = 900) -> list[dict]:
    """
    Fail jobs whose worker died mid-run, returning the reaped rows so the
    caller can release their quota.

    Deliberately returns the rows rather than releasing quota itself: all
    quota math stays in reserve/release_listing_usage so there's one place
    it can be wrong, instead of two that can drift.
    """
    if not configured:
        return []
    try:
        resp = requests.post(
            f"{_RPC_URL}/reap_stale_generation_jobs",
            headers=_HEADERS,
            json={"p_stale_seconds": stale_seconds},
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [JOBS] WARNING: reap failed ({exc})")
        return []
    return rows if isinstance(rows, list) else []


def release_quota(user_id: str, amount: int, job_id: str = "") -> str:
    """
    Hand unused reservation back via the same RPC the web app uses.

    This is the worker's half of the quota contract: the web route reserves
    at enqueue, the worker releases whatever wasn't produced. If this fails
    the customer is over-charged, so it's logged loudly rather than ignored.
    """
    if amount <= 0 or not configured:
        outcome = "unknown"
    else:
        try:
            resp = requests.post(
                f"{_RPC_URL}/release_listing_usage", headers=_HEADERS,
                json={"p_user_id": user_id, "p_release": int(amount), "p_daily_tracking": True}, timeout=15,
            )
            resp.raise_for_status()
            outcome = "released"
        except requests.RequestException as exc:
            print(f"  [JOBS] ERROR: could not release {amount} quota for user {user_id} ({exc})")
            outcome = "release_pending"
    if job_id and configured:
        _patch(job_id, {"quota_status": outcome})
    return outcome



def _patch(job_id: str, payload: dict) -> None:
    if not configured:
        return
    # "now()" is a Postgres expression, not a value PostgREST will evaluate —
    # substitute a real UTC timestamp before sending.
    if payload.get("heartbeat_at") == "now()" or payload.get("finished_at") == "now()":
        from datetime import datetime, timezone

        stamp = datetime.now(timezone.utc).isoformat()
        for key in ("heartbeat_at", "finished_at"):
            if payload.get(key) == "now()":
                payload[key] = stamp
    try:
        resp = requests.patch(
            _REST_URL,
            headers={**_HEADERS, "Prefer": "return=minimal"},
            params={"id": f"eq.{job_id}"},
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"  [JOBS] WARNING: update failed for job {job_id} ({exc})")
