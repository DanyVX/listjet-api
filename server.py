"""
server.py — ListJet Web API
============================
Thin FastAPI wrapper around the ListJet pipeline so the web dashboard
can generate CSVs. Uses the tested `main.py --json` CLI contract via
subprocess — the pipeline code itself is untouched.

Run locally:
    pip install -r requirements-server.txt
    uvicorn server:app --host 0.0.0.0 --port 8000

Deploy (Render/Railway free tier):
    Start command:  uvicorn server:app --host 0.0.0.0 --port $PORT
    Env vars:       EBAY_APP_ID_1/EBAY_CERT_ID_1, _2, _3, ... (one pair per
                    approved keyset — see .env.example), or the single
                    EBAY_APP_ID/EBAY_CERT_ID pair for one keyset
                    LISTJET_API_KEY   (any random string; the web app
                                       must send it as X-API-Key)
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse, JSONResponse
from pydantic import BaseModel, Field

load_dotenv()

logger = logging.getLogger("listjet.server")
logging.basicConfig(level=logging.INFO)

# --- Error reporting -------------------------------------------------------
# Sentry is the alerting channel; the logger stays the debugging channel. Both
# run, always. Without SENTRY_DSN (local dev, CI) the whole thing is inert —
# no init, and report_error degrades to a plain logger.exception call — so a
# missing env var can never be the reason a request fails.
try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
except ImportError:  # dependency not installed (older deploy, minimal env)
    sentry_sdk = None

_SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
if sentry_sdk and _SENTRY_DSN:
    sentry_sdk.init(
        dsn=_SENTRY_DSN,
        integrations=[FastApiIntegration()],
        traces_sample_rate=0.1,
        # Customer emails / item data must not leave this box.
        send_default_pii=False,
        environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
    )
    logger.info("sentry initialised")


def report_error(message: str, **context) -> None:
    """Log a failure and, when Sentry is configured, alert on it.

    Used for the failures that are silent by nature — a subprocess that
    produced nothing parseable, a worker tick that crashed — where nobody is
    watching the log stream at the moment it happens.
    """
    logger.error("%s | %s", message, context or "")
    if not (sentry_sdk and _SENTRY_DSN):
        return
    with sentry_sdk.push_scope() as scope:
        for key, value in context.items():
            scope.set_extra(key, value)
        exc = sys.exc_info()[1]
        if exc is not None:
            sentry_sdk.capture_exception(exc)
        else:
            sentry_sdk.capture_message(message, level="error")

HERE = Path(__file__).parent
CORE = HERE / "core"

# core/ modules import each other by bare name (import config, import pricing),
# so core/ must be on the path before any of them can be imported here. The
# per-function sys.path.insert calls further down predate this and are now
# redundant, but harmless — left alone rather than touched in the same change
# as the worker.
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

import jobs  # noqa: E402  — needs CORE on sys.path first

API_KEY = os.getenv("LISTJET_API_KEY", "")
# Auth is required by default. Set LISTJET_ALLOW_NO_AUTH=1 to explicitly
# run without an API key (local dev only) — an unset/empty LISTJET_API_KEY
# no longer silently disables auth.
ALLOW_NO_AUTH = os.getenv("LISTJET_ALLOW_NO_AUTH", "").strip().lower() in ("1", "true", "yes")
if not API_KEY and not ALLOW_NO_AUTH:
    print(
        "[server] WARNING: LISTJET_API_KEY is not set — /generate will reject "
        "all requests with 503 until it's configured. Set LISTJET_API_KEY, or "
        "set LISTJET_ALLOW_NO_AUTH=1 to explicitly run without auth (dev only).",
        file=sys.stderr,
    )
# Hard operational ceiling on items-per-run, NOT plan enforcement — the
# listjet-web /api/process-listings route is the actual source of truth
# for plan limits (it atomically reserves against the caller's real
# monthly/daily quota via reserve_listing_usage() before ever calling this
# API, and sends the already-quota-correct amount as max_items). This cap
# just stops a single subprocess run from being unbounded if that upstream
# check is ever bypassed or misconfigured, so it's set to the highest
# amount any plan should ever need in one run (Business: 3000/mo) rather
# than an arbitrary small number.
MAX_ITEMS_CAP = int(os.getenv("LISTJET_MAX_ITEMS", "3000"))
# Used as-is by the blocking /generate endpoint, where subprocess.run(...,
# timeout=TIMEOUT_S) bounds the whole process end-to-end in one call — no
# separate finalize phase there, so this maps 1:1 onto that route's own
# 300s Vercel ceiling (listjet-web/app/api/process-listings/route.ts).
TIMEOUT_S = int(os.getenv("LISTJET_TIMEOUT", "300"))

# The streaming endpoint (/generate/stream) is different: it reads
# progress events off the subprocess as they happen, THEN does a second,
# separate read to collect the final JSON payload (CSV content + every
# listing's full HTML description) once the subprocess exits. Both phases
# used to share one 300s deadline, with the finalize read getting whatever
# time was left over from the streaming phase — a run whose streaming
# phase (bounded by real eBay API latency, not item count) ran long left
# almost nothing for the finalize read, killing the process right after
# every stage had already shown "done" in the UI.
#
# The listjet-web stream route also has its own hard maxDuration=300
# ceiling that Vercel enforces — and critically, Vercel's clock starts
# when the request reaches VERCEL, not when this process starts. Auth
# verification, the Supabase quota-reservation RPC, and the category-
# rules fetch all happen on the Vercel side BEFORE it ever calls this
# service, so Vercel's 300s budget is already partially spent by the time
# this code's own clock starts. A first attempt at this fix used a 20s
# margin (220 + 60 = 280) and that wasn't enough — Vercel's proxy killed
# the connection outright before this timeout could fire, which produces
# a raw "connection lost" error instead of this code's own clean timeout
# message. Widened to an 80s margin so Vercel-side overhead has room to
# vary without eating into it.
STREAM_DEADLINE_S = int(os.getenv("LISTJET_STREAM_TIMEOUT", "170"))
FINALIZE_TIMEOUT_S = int(os.getenv("LISTJET_FINALIZE_TIMEOUT", "50"))

# ── Background job worker ────────────────────────────────────────────────
# Jobs have NO request attached, so none of the ceilings above apply — the
# whole reason the queue exists is that Vercel's 300s function limit made
# large runs impossible and wasn't ours to raise. What remains is a generous
# absolute cap so a genuinely stuck pipeline can't hold a worker slot (and
# the customer's quota) forever.
JOB_TIMEOUT_S = int(os.getenv("LISTJET_JOB_TIMEOUT", "1800"))
JOB_POLL_SECONDS = int(os.getenv("LISTJET_JOB_POLL_SECONDS", "5"))
# A job whose heartbeat goes quiet for this long is assumed dead (worker
# killed by a deploy/restart/OOM) and is failed so its quota comes back.
# Must comfortably exceed JOB_TIMEOUT_S or a slow-but-healthy run gets
# reaped out from under itself.
JOB_STALE_SECONDS = int(os.getenv("LISTJET_JOB_STALE_SECONDS", str(JOB_TIMEOUT_S + 300)))
# Progress writes are throttled to this — the pipeline emits an event per
# item, and a 500-item run writing 500 rows would be pure noise against a UI
# that polls every 2s.
JOB_PROGRESS_INTERVAL_S = 2.0

# Set by POST /jobs/claim-hint so a freshly enqueued job starts in ~0s
# instead of waiting out the poll interval.
_job_wakeup = asyncio.Event()

# Cap how many pipeline subprocesses run at once. Each one is a real Python
# process doing network I/O + CSV building — unbounded concurrency on a
# small instance (e.g. Render free tier) can OOM or starve every other
# request. Excess requests fail fast with a clear "server busy" message
# instead of queueing invisibly behind a wall of subprocesses.
MAX_CONCURRENT_GENERATIONS = int(os.getenv("LISTJET_MAX_CONCURRENT", "4"))
_generation_slots = asyncio.Semaphore(MAX_CONCURRENT_GENERATIONS)

# Reject a second concurrent /generate for the same account — defends
# against double-clicks, duplicate browser tabs, or retried requests
# racing each other and doing (and billing) the same work twice.
_active_accounts: set[str] = set()
_active_accounts_lock = asyncio.Lock()

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ITEM_ID_RE = re.compile(r"^\d{9,19}$")
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

app = FastAPI(title="ListJet API", version="1.0")

@app.exception_handler(HTTPException)
async def structured_http_error(_request, exc):
    from core.app_error import structured_error
    detail = exc.detail
    if isinstance(detail, dict):
        payload = structured_error(detail.get("message", "Request failed"), detail.get("code", "UNKNOWN_ERROR"), detail.get("quota_status", "unknown"))
    else:
        payload = structured_error(detail)
    # Keep `detail` for existing proxy routes while upgrading their parsers.
    return JSONResponse(status_code=exc.status_code, content={**payload, "detail": payload["message"]}, headers=exc.headers)


# CORS defaults to NO browser origins, not "*". Nothing in the product needs
# it: listjet-web calls this API server-to-server from its own route handlers
# (which carry the X-API-Key), and a server-to-server call isn't subject to
# CORS at all. A "*" default meant any website could put a logged-out visitor's
# browser onto these endpoints — harmless without the API key, but it also
# advertised the surface and would have quietly enabled key leakage if a key
# ever reached client code. Set LISTJET_CORS only if a browser genuinely needs
# to call this API directly.
_cors_origins = [o.strip() for o in os.getenv("LISTJET_CORS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["POST", "GET"],
        allow_headers=["*"],
    )


class GenerateRequest(BaseModel):
    # Two mutually-usable entry points:
    #   1. keyword + seller  — discover items by searching a supplier
    #   2. item_ids          — list exactly these eBay item numbers
    # The endpoint validates that at least one is fully provided.
    keyword: str | None = Field(default=None, max_length=120)
    seller: str | None = Field(default=None, max_length=80)
    # 500, raised from 200: the job queue removed the request-timeout
    # ceiling that made large runs unsafe. Kept in sync with
    # MAX_ITEMS_PER_RUN in listjet-web/lib/generation-request.ts.
    item_ids: list[str] | None = Field(default=None, max_length=500)
    min_price: float | None = Field(default=None, ge=0)
    max_price: float | None = Field(default=None, ge=0)
    condition: str = Field(default="ANY", pattern="^(ANY|NEW|USED)$")
    quantity: int = Field(default=1, ge=1, le=999)
    max_items: int = Field(default=25, ge=1, le=3000)
    location: str = Field(min_length=4, max_length=60)   # "City,ST" (US) or free text (UK)
    # US 5-digit ZIP, or a UK postcode (e.g. "SW1A 1AA") — which one is
    # actually enforced for a given run is main.py's job (it knows the
    # store's country from the loaded config); this pattern only rejects
    # obviously-neither-format garbage before it reaches the subprocess.
    postal: str = Field(pattern=r"^(\d{5}|[A-Za-z]{1,2}\d[A-Za-z\d]?\s*\d[A-Za-z]{2})$")
    dispatch: int = Field(default=3, ge=0, le=30)
    # Optional returns-policy override (else config defaults apply):
    #   { accepted: bool, within: "Days_14|Days_30|Days_60", paid_by: "Seller|Buyer" }
    # When accepted is false the follow-on return fields are dropped.
    returns: dict | None = None
    # Optional shipping override (else config's per-marketplace default
    # applies — see core/config.py's _shipping_defaults): { service: str }.
    # service must be a real eBay File Exchange ShippingService enum value
    # (e.g. "RoyalMail2ndClassStandard", "USPSPriority"), not a plain
    # carrier name — the seller is expected to supply the exact value from
    # their own eBay account.
    shipping: dict | None = None
    # Optional pricing overrides (else config defaults apply)
    pricing: dict | None = None
    # Optional store/site override: "US" (general eBay), "eBayMotors" (US
    # auto parts), or "UK" (general eBay UK)
    site_id: str | None = Field(default=None, pattern="^(US|UK|eBayMotors)$")
    # Optional store-profile overrides — resolved server-side by the web
    # app from the caller's selected store (listjet-web/stores table), not
    # something the browser is expected to compute itself. Same
    # optional-field style as site_id: omit to keep whatever config.json
    # defaults to.
    marketplace: str | None = Field(default=None, pattern="^(EBAY_US|EBAY_GB)$")
    country: str | None = Field(default=None, max_length=2)
    currency: str | None = Field(default=None, max_length=3)
    # Opaque per-tenant identifier. Used to scope the "seen items" dedupe
    # registry (and the one-generation-at-a-time guard below) so one
    # tenant's search doesn't silently mark items as unavailable for
    # another tenant sourcing the same supplier/keyword. Optional so the
    # CLI / single-tenant deployments keep working without it.
    #
    # As of listjet-web's multi-store launch, this holds the *store's* id,
    # not the customer's — each store gets its own isolated dedupe/guard
    # scope, and a customer with several stores can run generations for
    # more than one of them at the same time. Nothing here needed to
    # change to support that: this field was always an opaque partition
    # key, never assumed to be a user id.
    account_id: str | None = Field(default=None, max_length=128)

    # ── Pricing modes ──────────────────────────────────────────────
    # "automatic" (default) uses the configured formula for every item.
    # "manual" uses manual_prices for any item id present there, and falls
    # back to the automatic formula for anything missing from that map.
    pricing_mode: str = Field(default="automatic", pattern="^(automatic|manual)$")
    manual_prices: dict[str, float] | None = None
    # Batch-wide adjustments applied after per-item pricing.
    bulk_adjust_pct: float | None = Field(default=None, ge=-95, le=1000)
    round_99: bool = False
    price_floor: float | None = Field(default=None, ge=0)
    price_ceiling: float | None = Field(default=None, ge=0)
    locked_items: list[str] | None = None
    # Item ids the user explicitly chose to KEEP even though they were
    # already listed before — the dedupe registry skips repeats by default,
    # and the UI asks the user per item whether to keep or skip.
    allow_duplicates: list[str] | None = Field(default=None, max_length=500)

    # ── Listing description theme ──────────────────────────────────
    # "dark" (default), "light", or "slate"; optional custom colours.
    description_theme: str | None = Field(default=None, pattern="^(dark|light|slate)$")
    description_colors: dict | None = None

    # ── Category overrides ───────────────────────────────────────────
    # Keyword fragment -> eBay category id, resolved server-side by the web
    # app from the store's saved rules (listjet-web's store_category_rules
    # table). Passed straight through to categories.resolve_category()'s
    # own keyword_map argument, which already takes priority over the
    # source item's category and the title-match guess — see
    # core/categories.py and core/build.py.
    category_map: dict[str, str] | None = None


def _has_ebay_creds() -> bool:
    if os.getenv("EBAY_APP_ID_1") and os.getenv("EBAY_CERT_ID_1"):
        return True
    return bool(os.getenv("EBAY_APP_ID")) and bool(os.getenv("EBAY_CERT_ID"))


def _check_api_key(x_api_key: str) -> None:
    if not API_KEY and not ALLOW_NO_AUTH:
        raise HTTPException(503, "Server auth not configured (LISTJET_API_KEY missing)")
    # Constant-time comparison — a naive `!=` leaks timing information an
    # attacker could use to brute-force the key one byte at a time.
    if API_KEY and not hmac.compare_digest(x_api_key or "", API_KEY):
        raise HTTPException(401, "Invalid API key")


@app.on_event("startup")
def _sync_taxonomy_on_startup() -> None:
    """
    Populate the full eBay category taxonomy once, in the background, when
    the server has credentials. The app ships with a small bootstrap
    category file so leaf/parent validation is correct out of the box; this
    upgrades it to eBay's complete tree without any manual step in
    production. No-op (keeps the bootstrap) when creds are missing, so local
    dev and CI are unaffected.
    """
    if not _has_ebay_creds():
        return

    def _run() -> None:
        if str(CORE) not in sys.path:
            sys.path.insert(0, str(CORE))
        try:
            import categories as _categories  # noqa: PLC0415
            import build_taxonomy as _bt      # noqa: PLC0415
        except Exception:
            logger.exception("taxonomy startup sync failed to import — continuing with bootstrap categories")
            return

        # Each marketplace synced independently — one failing (e.g. a
        # marketplace eBay's Taxonomy API doesn't like yet) shouldn't stop
        # the others from getting their full tree.
        for marketplace in ("EBAY_US", "EBAY_GB"):
            try:
                if _categories.synced(marketplace):
                    continue  # full tree already bundled/synced for this marketplace
                data = _bt.fetch_taxonomy(marketplace)
                (CORE / "data").mkdir(parents=True, exist_ok=True)
                _bt.output_file_for(marketplace).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                logger.info("taxonomy synced for %s: %d categories", marketplace, len(data.get("categories", {})))
            except Exception:
                logger.exception("taxonomy startup sync failed for %s — continuing with bootstrap categories", marketplace)

    import threading
    threading.Thread(target=_run, name="taxonomy-sync", daemon=True).start()


# ════════════════════════════════════════════════════════════════════
#  BACKGROUND GENERATION WORKER
# ════════════════════════════════════════════════════════════════════
# Claims queued generation_jobs rows and runs them with no request attached.
# See core/jobs.py for why this exists and supabase-migration-generation-jobs
# .sql for the schema + atomic claim.
#
# Everything in core/jobs.py is BLOCKING requests-based I/O (same pattern as
# core/dedupe.py), so every call is dispatched through asyncio.to_thread —
# calling them directly would stall the entire FastAPI process on each poll.

_worker_state: dict[str, object] = {"last_poll_at": None, "running_job": None}


async def _run_job(job: dict) -> None:
    """Execute one claimed job end to end and write its terminal state."""
    job_id = str(job["id"])
    user_id = str(job["user_id"])
    account_id = str(job["store_id"])
    granted = int(job.get("granted") or 0)
    request_payload = job.get("request") or {}

    run_id = uuid.uuid4().hex[:12]
    workdir = Path(tempfile.gettempdir()) / f"listjet_job_{run_id}"
    workdir.mkdir(parents=True, exist_ok=True)

    proc: asyncio.subprocess.Process | None = None
    stdout_task: asyncio.Task | None = None
    rows_produced = 0
    canceled = False

    try:
        # The stored request was sanitized by the web enqueue route, but it
        # still has to survive Pydantic here — the worker is replaying data
        # from a table, and a malformed row shouldn't crash the loop.
        try:
            req = GenerateRequest(**request_payload)
        except Exception as exc:
            await asyncio.to_thread(
                jobs.finish, job_id, "failed",
                error=f"This run's saved settings couldn't be read back: {exc}",
            )
            await asyncio.to_thread(jobs.release_quota, user_id, granted, job_id)
            return

        item_ids = [i for i in (req.item_ids or []) if _ITEM_ID_RE.match(i)]
        cfg_path = _write_run_config(req, workdir)
        cmd, _max_items = _build_cmd(req, account_id, item_ids, workdir, cfg_path, events=True)

        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(CORE),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Same concurrent-drain requirement as the streaming endpoint: the
        # child writes its whole result to stdout at the end, and if nobody
        # is reading, a payload bigger than the pipe buffer deadlocks both
        # sides forever. See the long comment in _stream_generation.
        stdout_chunks: list[bytes] = []

        async def _drain_stdout() -> None:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return
                stdout_chunks.append(chunk)

        stdout_task = asyncio.ensure_future(_drain_stdout())

        loop = asyncio.get_event_loop()
        deadline = loop.time() + JOB_TIMEOUT_S
        last_progress_write = 0.0
        last_cancel_check = 0.0
        stderr_tail: list[str] = []
        timed_out = False

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = await asyncio.wait_for(proc.stderr.readline(), timeout=min(remaining, 30))
            except asyncio.TimeoutError:
                if loop.time() >= deadline:
                    timed_out = True
                    break
                # Not dead, just quiet (a slow eBay call). Keep the heartbeat
                # fresh so the reaper doesn't mistake this for a dead worker.
                await asyncio.to_thread(jobs.heartbeat, job_id)
                continue
            if not line:
                break

            text = line.decode("utf-8", errors="replace").rstrip("\n")
            if text.startswith("@@EVT@@"):
                try:
                    event = json.loads(text[len("@@EVT@@"):])
                except json.JSONDecodeError:
                    continue
                now = loop.time()
                if now - last_progress_write >= JOB_PROGRESS_INTERVAL_S:
                    last_progress_write = now
                    await asyncio.to_thread(jobs.update_progress, job_id, event)
            else:
                stderr_tail.append(text)
                if len(stderr_tail) > 200:
                    stderr_tail.pop(0)

            # Cancellation is cooperative — checked between events rather
            # than mid-item, so a canceled run still reconciles against the
            # rows it actually produced instead of guessing.
            now = loop.time()
            if now - last_cancel_check >= 3.0:
                last_cancel_check = now
                if await asyncio.to_thread(jobs.is_cancel_requested, job_id):
                    canceled = True
                    break

        if timed_out or canceled:
            status = "canceled" if canceled else "failed"
            message = (
                "Canceled — unused quota reconciliation is in progress."
                if canceled
                else f"This run exceeded the {JOB_TIMEOUT_S // 60}-minute limit and was stopped."
            )
            await asyncio.to_thread(jobs.finish, job_id, status, error=message)
            await asyncio.to_thread(jobs.release_quota, user_id, granted, job_id)
            return

        try:
            await asyncio.wait_for(stdout_task, timeout=FINALIZE_TIMEOUT_S)
        except asyncio.TimeoutError:
            pass
        stdout_bytes = b"".join(stdout_chunks)
        await proc.wait()

        try:
            result = json.loads(stdout_bytes.decode("utf-8", errors="replace").strip().splitlines()[-1])
        except Exception:
            report_error(
                "job produced no parseable JSON",
                job_id=job_id,
                exit_code=proc.returncode,
                stderr_tail=" | ".join(stderr_tail[-40:]) or "(empty)",
            )
            await asyncio.to_thread(
                jobs.finish, job_id, "failed",
                error="Something went wrong while generating your listings. Please try again.",
            )
            await asyncio.to_thread(jobs.release_quota, user_id, granted, job_id)
            return

        status = result.get("status")
        if status == "success":
            payload = _finalize_success(result)
            rows_produced = int(payload.get("rows") or 0)
            await asyncio.to_thread(jobs.finish, job_id, "succeeded", result=payload)
        elif status == "empty":
            await asyncio.to_thread(
                jobs.finish, job_id, "succeeded",
                result={
                    "status": "empty",
                    "message": result.get("message", "No new items."),
                    "duplicates": result.get("duplicates", []),
                },
            )
        else:
            errors = result.get("errors") or ["unknown error"]
            await asyncio.to_thread(
                jobs.finish, job_id, "failed",
                error="; ".join(str(e) for e in errors)[:500],
                error_code="EBAY_DAILY_LIMIT_EXCEEDED" if status == "quota_exhausted" else "UPSTREAM_ERROR",
            )

        # Reconcile: hand back everything reserved but not produced.
        await asyncio.to_thread(jobs.release_quota, user_id, max(0, granted - rows_produced), job_id)

    except Exception as exc:
        report_error("job crashed", job_id=job_id, user_id=user_id)
        await asyncio.to_thread(
            jobs.finish, job_id, "failed",
            error="Something went wrong while generating your listings. Please try again.",
        )
        await asyncio.to_thread(jobs.release_quota, user_id, max(0, granted - rows_produced), job_id)
        del exc
    finally:
        if stdout_task is not None and not stdout_task.done():
            stdout_task.cancel()
            try:
                await stdout_task
            except (asyncio.CancelledError, Exception):
                pass
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            except Exception:
                logger.exception("failed to kill job subprocess (job %s)", job_id)
        try:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass


async def _job_worker_loop() -> None:
    """
    Poll Supabase for queued generation jobs and execute them in the
    background. There is deliberately no HTTP request attached to this work,
    so large runs are not limited by Vercel's request timeout.

    core/jobs.py uses blocking requests, so every queue operation is dispatched
    through asyncio.to_thread. Calling jobs.claim_job() directly from this
    coroutine would block the entire FastAPI event loop while Supabase responds.
    """
    if not jobs.configured:
        jobs._warn_unconfigured()
        return

    logger.info(
        "generation worker started (poll=%ss, timeout=%ss, stale=%ss)",
        JOB_POLL_SECONDS,
        JOB_TIMEOUT_S,
        JOB_STALE_SECONDS,
    )

    # Reaping on every five-second poll is unnecessary traffic. A dead worker
    # only needs to be detected within the stale window, so once per minute is
    # plenty while still making recovery reasonably quick.
    reap_interval = int(os.getenv("LISTJET_JOB_REAP_INTERVAL", "60"))
    last_reap_at = 0.0

    while True:
        try:
            now = asyncio.get_running_loop().time()
            _worker_state["last_poll_at"] = datetime.now(timezone.utc).isoformat()

            # Return quota for jobs whose worker died mid-run. The RPC marks
            # those rows failed and returns the affected rows; quota release
            # stays here so all quota arithmetic remains in one place.
            if now - last_reap_at >= max(1, reap_interval):
                last_reap_at = now
                stale_jobs = await asyncio.to_thread(
                    jobs.reap_stale, JOB_STALE_SECONDS
                )
                for stale in stale_jobs:
                    stale_id = str(stale.get("id") or "")
                    stale_user = str(stale.get("user_id") or "")
                    stale_granted = int(stale.get("granted") or 0)
                    logger.warning(
                        "reaped stale generation job %s (user=%s, granted=%s)",
                        stale_id,
                        stale_user,
                        stale_granted,
                    )
                    if stale_user and stale_granted > 0:
                        await asyncio.to_thread(
                            jobs.release_quota, stale_user, stale_granted, stale_id
                        )

            # claim_generation_job() performs the atomic SELECT/UPDATE inside
            # Postgres using FOR UPDATE SKIP LOCKED. Never replace this with a
            # separate SELECT followed by UPDATE or two worker processes could
            # run the same customer job twice.
            job = await asyncio.to_thread(jobs.claim_job)

            if job:
                job_id = str(job.get("id") or "")
                account_id = str(job.get("store_id") or "")

                if not job_id:
                    logger.error("claim_job returned a row without an id; ignoring it")
                else:
                    # Respect the same per-store guard used by the request
                    # endpoints. A queued job must never race another run for
                    # the same store and double-generate/bill listings.
                    async with _active_accounts_lock:
                        if account_id in _active_accounts:
                            logger.info(
                                "job %s claimed but store %s is already active; returning job to queue",
                                job_id,
                                account_id or "<none>",
                            )
                            await asyncio.to_thread(
                                jobs._patch,
                                job_id,
                                {"status": "queued", "started_at": None},
                            )
                            job = None
                        else:
                            _active_accounts.add(account_id)

                    if job:
                        # This is normally immediately available because the
                        # worker is the only consumer in this process, but keep
                        # the semaphore here so the same guard remains valid if
                        # worker execution is expanded later.
                        acquired = False
                        try:
                            await _generation_slots.acquire()
                            acquired = True
                            _worker_state["running_job"] = job_id
                            await _run_job(job)
                        finally:
                            _worker_state["running_job"] = None
                            if acquired:
                                _generation_slots.release()
                            async with _active_accounts_lock:
                                _active_accounts.discard(account_id)

                        # A job was just completed, so immediately try the next
                        # one instead of sleeping for the normal poll interval.
                        continue

        except asyncio.CancelledError:
            logger.info("generation worker stopping")
            raise
        except Exception:
            # A broken poll/claim/reap must never kill the worker task. The next
            # loop iteration can recover from transient Supabase/network errors.
            report_error("generation worker tick failed — continuing")

        # Sleep until the next scheduled poll, or wake immediately when the web
        # enqueue route calls POST /jobs/claim-hint.
        try:
            await asyncio.wait_for(
                _job_wakeup.wait(), timeout=max(0.1, JOB_POLL_SECONDS)
            )
        except asyncio.TimeoutError:
            pass
        finally:
            _job_wakeup.clear()


@app.on_event("startup")
async def _start_job_worker() -> None:
    app.state.job_worker = asyncio.create_task(_job_worker_loop())


@app.on_event("shutdown")
async def _stop_job_worker() -> None:
    task = getattr(app.state, "job_worker", None)
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


@app.post("/jobs/claim-hint")
def claim_hint(x_api_key: str = Header(default="")):
    """
    Nudge the worker to poll immediately.

    Purely a latency optimisation — the job is already durably queued, so if
    this never arrives it just starts up to one poll interval later. The web
    enqueue route calls it fire-and-forget for exactly that reason.
    """
    _check_api_key(x_api_key)
    _job_wakeup.set()
    return {"ok": True}


@app.get("/health")
def health():
    """
    Liveness plus the two things worth alerting on: whether the generation
    worker is still polling, and how much eBay keyset quota is left.
    """
    from auth import usage_snapshot  # noqa: PLC0415

    try:
        keysets = usage_snapshot()
    except Exception:
        keysets = {}

    return {
        "ok": True,
        "creds": _has_ebay_creds(),
        "worker": {
            "enabled": jobs.configured,
            "last_poll_at": _worker_state.get("last_poll_at"),
            "running_job": _worker_state.get("running_job"),
        },
        "ebay_keysets": keysets,
    }


class PreviewRequest(BaseModel):
    item_id: str = Field(pattern=r"^\d{9,19}$")
    account_id: str | None = Field(default=None, max_length=128)


@app.post("/item-preview")
def item_preview(req: PreviewRequest, x_api_key: str = Header(default="")):
    """
    Lightweight lookup for the interactive single-item flow: the web UI
    calls this as the user adds each item number, so they see the item's
    title/price (or a clear error) immediately instead of finding out at
    the end of the session. Costs one eBay Browse call; nothing is built,
    nothing is marked seen, no user quota is consumed.

    Runs in-process (unlike /generate's subprocess) because it's a single
    read-only API call with nothing to isolate.
    """
    _check_api_key(x_api_key)
    if not _has_ebay_creds():
        raise HTTPException(500, "Server missing eBay credentials")

    account_id = (req.account_id or "").strip()
    if account_id and not _ACCOUNT_ID_RE.match(account_id):
        raise HTTPException(400, "Invalid account identifier")

    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    import search as _search              # noqa: PLC0415 — lazy, needs CORE on path
    import dedupe as _dedupe              # noqa: PLC0415
    from auth import EbayAuthError, EbayQuotaExhaustedError  # noqa: PLC0415

    try:
        detail = _search.fetch_detail(req.item_id)
    except EbayQuotaExhaustedError as exc:
        raise HTTPException(429, str(exc))
    except EbayAuthError:
        raise HTTPException(503, "The listing service is temporarily unavailable. Please try again shortly.")
    except Exception:
        logger.exception("item preview failed for %s", req.item_id)
        raise HTTPException(502, "Couldn't reach eBay to look up that item — try again in a moment.")

    if not detail:
        return {
            "ok": False,
            "item_id": req.item_id,
            "error": "Item not found — check the number and that the listing is still active on eBay.",
        }

    price = (detail.get("price") or {})
    # Warn at add-time instead of surprising the user at generate-time — and
    # surface *when/how* it was listed before so the seller can decide.
    prior = _dedupe.get_record(req.item_id, account_id=account_id)
    already_listed = bool(prior)
    return {
        "ok": True,
        "item_id": req.item_id,
        "title": (detail.get("title") or "")[:120],
        "price": price.get("value"),
        "currency": price.get("currency", "USD"),
        "image": (detail.get("image") or {}).get("imageUrl", ""),
        "seller": (detail.get("seller") or {}).get("username", ""),
        "already_listed": already_listed,
        "match_state": prior.get("state", "legacy_processed") if prior else None,
        "matched_at": prior.get("updated_at") if prior else None,
        "match_reason": "Previously processed in ListJet" if prior else None,
        "prior_listing": {
            "match_state": prior.get("state", "legacy_processed"),
            "matched_at": prior.get("updated_at", ""),
            "first_seen": prior.get("first_seen", ""),
            "our_price": prior.get("our_price", 0.0) or 0.0,
            "ebay_item_num": prior.get("ebay_item_num", ""),
        } if already_listed else None,
    }


@app.get("/categories/search")
def categories_search(q: str, marketplace: str = "EBAY_US", x_api_key: str = Header(default="")):
    """
    Type-ahead lookup for the category-mapping UI: ranked leaf-category
    candidates matching `q`. Reads the same bundled/synced taxonomy
    categories.resolve_category() itself uses — no eBay call, no cost.
    """
    _check_api_key(x_api_key)
    if marketplace not in ("EBAY_US", "EBAY_GB"):
        raise HTTPException(400, "Unknown marketplace")
    q = (q or "").strip()
    if not q:
        return {"results": []}

    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    import categories as _categories  # noqa: PLC0415

    return {"results": _categories.search(q, marketplace=marketplace, limit=20)}


# Identity/format-defining columns a revise upload must not change — see
# the CSV live-edit locked-field policy in the multi-store plan. Any
# other column (Title, Description, StartPrice, Quantity, PicURL,
# shipping/returns, Location/PostalCode/Country, DispatchTimeMax) is
# editable. C:* item-specifics columns are locked too — checked
# separately below since it's a prefix match, not an exact column name.
_LOCKED_REVISE_COLUMNS = {"CustomLabel", "Category", "Format", "Duration", "ConditionID"}


def _is_locked_revise_column(col: str) -> bool:
    return col in _LOCKED_REVISE_COLUMNS or col.startswith("C:")


class ReviseCsvRow(BaseModel):
    # The full original row exactly as it appeared in the generated CSV
    # (column name -> value), including the dynamic Action(SiteID=...)
    # column. Required (not just the edited fields) so this endpoint can
    # verify locked fields weren't touched by diffing original vs edits
    # itself — it never trusts the caller's own claim of what changed.
    original: dict[str, str]
    # Only the columns actually being changed.
    edits: dict[str, str] = Field(default_factory=dict)


class ReviseCsvRequest(BaseModel):
    rows: list[ReviseCsvRow] = Field(min_length=1, max_length=200)


@app.post("/revise-csv")
def revise_csv(req: ReviseCsvRequest, x_api_key: str = Header(default="")):
    """
    Turn edited listing rows back into a ready-to-upload eBay bulk CSV
    with Action=Revise. Locked (identity/format-defining) columns are
    enforced HERE, not just hidden in the UI — a request that tries to
    change one is rejected outright rather than silently ignored.
    Stateless and ownership-agnostic by design: which run/rows a caller
    is allowed to revise is the web app's job to check before calling
    this, same as /generate's plan-quota enforcement lives in
    listjet-web, not here.
    """
    _check_api_key(x_api_key)

    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    import build as _build  # noqa: PLC0415
    from edited_row import validate_edited_row

    final_rows = []
    for i, item in enumerate(req.rows):
        original = dict(item.original)
        edits = dict(item.edits)
        errors = validate_edited_row(edits)
        if errors:
            raise HTTPException(422, f"Row {i + 1}: " + "; ".join(errors.values()))
        for col, new_val in edits.items():
            if _is_locked_revise_column(col) and str(original.get(col, "")) != str(new_val):
                raise HTTPException(
                    400,
                    f"Row {i + 1}: '{col}' can't be changed via revise — it's an identity/format field. "
                    "Regenerate the listing instead if it needs to change.",
                )

        merged = {**original, **edits}
        action_key = next((k for k in merged if k.startswith("Action(")), None)
        if not action_key:
            raise HTTPException(400, f"Row {i + 1}: original row is missing its Action(...) column.")
        merged[action_key] = "Revise"
        final_rows.append(merged)

    all_cols = _build.ebay_csv_columns(final_rows)
    csv_bytes = _build.ebay_csv_bytes(final_rows, all_cols)

    return Response(
        content=csv_bytes,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="ebay_revise.csv"'},
    )


def _validate_generate_request(req: GenerateRequest, x_api_key: str) -> tuple[str, list[str]]:
    """Shared request validation for /generate and /generate/stream.
    Returns (account_id, item_ids) or raises HTTPException."""
    _check_api_key(x_api_key)

    if not _has_ebay_creds():
        raise HTTPException(500, "Server missing eBay credentials")

    account_id = (req.account_id or "").strip()
    if account_id and not _ACCOUNT_ID_RE.match(account_id):
        raise HTTPException(400, "Invalid account identifier")

    # Exactly-one-of validation for the two entry points.
    item_ids = []
    seen = set()
    for raw_id in req.item_ids or []:
        iid = str(raw_id).strip()
        if not iid or iid in seen:
            continue
        seen.add(iid)
        if not _ITEM_ID_RE.match(iid):
            raise HTTPException(
                400, f"'{iid[:40]}' is not a valid eBay item number — "
                "item numbers are 9-19 digits (find them in the listing URL)."
            )
        item_ids.append(iid)
    if not item_ids and not ((req.keyword or "").strip() and (req.seller or "").strip()):
        raise HTTPException(
            400, "Provide either a supplier username and keyword to search, "
            "or a list of eBay item numbers to list directly."
        )
    return account_id, item_ids


@app.post("/generate")
async def generate(req: GenerateRequest, x_api_key: str = Header(default="")):
    account_id, item_ids = _validate_generate_request(req, x_api_key)

    reserved_account = False
    if account_id:
        async with _active_accounts_lock:
            if account_id in _active_accounts:
                raise HTTPException(
                    409, "A generation is already running for your account — "
                    "wait for it to finish before starting another."
                )
            _active_accounts.add(account_id)
            reserved_account = True

    try:
        acquired = False
        try:
            await asyncio.wait_for(_generation_slots.acquire(), timeout=1.0)
            acquired = True
        except asyncio.TimeoutError:
            raise HTTPException(
                503, "Server is at capacity — please try again in a few seconds."
            )

        try:
            return await asyncio.to_thread(_run_generation, req, account_id, item_ids)
        finally:
            if acquired:
                _generation_slots.release()
    finally:
        if reserved_account:
            async with _active_accounts_lock:
                _active_accounts.discard(account_id)


@app.post("/generate/stream")
async def generate_stream(req: GenerateRequest, x_api_key: str = Header(default="")):
    """
    Same pipeline as /generate, but streams progress as it happens via
    Server-Sent Events instead of blocking until the whole run finishes.
    Event shapes:
        {"type": "stage", "stage": "...", "status": "start"|"done", ...}
        {"type": "item",  "index": N, "total": N, "item_id": "...", "status": "...", ...}
        {"type": "result", "data": {...}}   -- final payload, same shape as /generate's body
        {"type": "error",  "status_code": N, "message": "..."}
    """
    account_id, item_ids = _validate_generate_request(req, x_api_key)

    reserved_account = False
    if account_id:
        async with _active_accounts_lock:
            if account_id in _active_accounts:
                raise HTTPException(
                    409, "A generation is already running for your account — "
                    "wait for it to finish before starting another."
                )
            _active_accounts.add(account_id)
            reserved_account = True

    acquired = False
    try:
        await asyncio.wait_for(_generation_slots.acquire(), timeout=1.0)
        acquired = True
    except asyncio.TimeoutError:
        if reserved_account:
            async with _active_accounts_lock:
                _active_accounts.discard(account_id)
        raise HTTPException(503, "Server is at capacity — please try again in a few seconds.")

    async def release():
        if acquired:
            _generation_slots.release()
        if reserved_account:
            async with _active_accounts_lock:
                _active_accounts.discard(account_id)

    return StreamingResponse(
        _stream_generation(req, account_id, item_ids, release),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable nginx/proxy buffering of SSE chunks
            "Connection": "keep-alive",
        },
    )


async def _stream_generation(req: GenerateRequest, account_id: str, item_ids: list[str], release):
    run_id = uuid.uuid4().hex[:12]
    workdir = Path(tempfile.gettempdir()) / f"listjet_{run_id}"
    workdir.mkdir(parents=True, exist_ok=True)

    def sse(payload: dict) -> str:
        if payload.get("type") == "error":
            from core.app_error import structured_error
            payload = {**structured_error(payload.get("message", "Generation failed"), payload.get("code", "UNKNOWN_ERROR"), payload.get("quota_status", "unknown")), **payload}
        return f"data: {json.dumps(payload)}\n\n"

    # Hoisted so the outer finally can always reach them. Starlette stops
    # iterating this generator the instant the client disconnects, which
    # throws GeneratorExit in here — if the subprocess isn't reachable from
    # the cleanup path at that point it just keeps running, burning eBay API
    # quota for a run nobody is waiting for any more. See the finally below.
    proc: asyncio.subprocess.Process | None = None
    stdout_task: asyncio.Task | None = None

    try:
        cfg_path = _write_run_config(req, workdir)
        cmd, _max_items = _build_cmd(req, account_id, item_ids, workdir, cfg_path, events=True)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(CORE),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception:
            logger.exception("failed to start pipeline subprocess (run %s)", run_id)
            yield sse({"type": "error", "status_code": 500,
                       "message": "Could not start generation. Please try again."})
            return

        # asyncio.wait_for (not asyncio.timeout — needs to run on 3.10+ too)
        # around each read, tracked against a deadline scoped to the
        # streaming phase only — see STREAM_DEADLINE_S/FINALIZE_TIMEOUT_S
        # above for why this isn't the full TIMEOUT_S.
        #
        # CRITICAL: stdout must be drained concurrently with stderr, not
        # after it. main.py writes its final result (the full CSV + every
        # listing's complete HTML description — easily hundreds of KB for
        # a real batch) to stdout in one shot at the very end. The OS pipe
        # buffer backing stdout is small (~64KB on Linux). If nothing is
        # reading stdout while the child tries to write more than that, the
        # write blocks — the child can't finish, so it never closes stderr
        # either, so a "read stderr to EOF, then read stdout" sequence
        # deadlocks: both sides wait on each other forever. This is why a
        # 10-item run (small output, fits the buffer) always worked while
        # a 25-item run (bigger output) hung indefinitely regardless of any
        # timeout value — the process wasn't slow, it was stuck, and no
        # timeout on its own makes a deadlocked read succeed; it only
        # decides how long to wait before giving up and killing it.
        stdout_chunks: list[bytes] = []

        async def _drain_stdout() -> None:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return
                stdout_chunks.append(chunk)

        stdout_task = asyncio.ensure_future(_drain_stdout())

        loop = asyncio.get_event_loop()
        deadline = loop.time() + STREAM_DEADLINE_S
        stderr_tail: list[str] = []
        timed_out = False
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = await asyncio.wait_for(proc.stderr.readline(), timeout=remaining)
            except asyncio.TimeoutError:
                timed_out = True
                break
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip("\n")
            if text.startswith("@@EVT@@"):
                try:
                    event = json.loads(text[len("@@EVT@@"):])
                    yield sse(event)
                except json.JSONDecodeError:
                    continue
            else:
                stderr_tail.append(text)
                if len(stderr_tail) > 200:
                    stderr_tail.pop(0)

        async def _cancel_stdout_task() -> None:
            # Await the cancellation rather than firing it and moving on —
            # an abandoned cancelled task logs a noisy (if harmless) "Task
            # was destroyed but it is pending" warning, which would only
            # muddy the exact logs this fix depends on being trustworthy.
            stdout_task.cancel()
            try:
                await stdout_task
            except (asyncio.CancelledError, Exception):
                pass

        if timed_out:
            await _cancel_stdout_task()
            proc.kill()
            await proc.wait()
            yield sse({"type": "error", "status_code": 504,
                       "message": "Generation timed out — try fewer items."})
            return

        # stderr hit EOF, which only happens once the process has actually
        # exited — stdout_task has been draining the whole time, so this
        # should resolve almost immediately, not need the full budget.
        try:
            await asyncio.wait_for(stdout_task, timeout=FINALIZE_TIMEOUT_S)
        except asyncio.TimeoutError:
            await _cancel_stdout_task()
            proc.kill()
        stdout_bytes = b"".join(stdout_chunks)
        await proc.wait()

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        try:
            result = json.loads(stdout_text.strip().splitlines()[-1])
        except Exception:
            # Logged as separate lines (not one multi-line message) so it's
            # actually visible in log viewers that truncate or collapse
            # multi-line entries.
            report_error(
                "streamed pipeline run produced no parseable JSON",
                run_id=run_id,
                exit_code=proc.returncode,
                stdout_bytes=len(stdout_bytes),
                stdout_tail=stdout_text[-2000:],
                stderr_lines=len(stderr_tail),
                stderr_tail=" | ".join(stderr_tail[-40:]) or "(empty)",
            )
            yield sse({"type": "error", "status_code": 500,
                       "message": "Something went wrong while generating your listings. "
                                  "Please try again — if this keeps happening, contact support."})
            return

        status = result.get("status")
        if status == "quota_exhausted":
            yield sse({"type": "error", "status_code": 429, "code": "EBAY_DAILY_LIMIT_EXCEEDED", "quota_status": "unknown",
                       "message": "; ".join(result.get("errors", ["eBay daily call limit reached"]))})
            return
        if status == "auth_error":
            logger.error("streamed pipeline run %s auth error: %s", run_id, result.get("errors"))
            yield sse({"type": "error", "status_code": 503, "code": "UPSTREAM_ERROR", "quota_status": "unknown",
                       "message": "The listing service is temporarily unavailable. Please try again shortly."})
            return
        if status == "error":
            errors = result.get("errors") or ["unknown error"]
            logger.warning("streamed pipeline run %s error: %s", run_id, errors)
            yield sse({"type": "error", "status_code": 422, "code": "VALIDATION_ERROR", "quota_status": "unknown",
                       "message": "; ".join(str(e) for e in errors)[:500]})
            return
        if status == "empty":
            yield sse({"type": "result", "data": {"status": "empty",
                       "message": result.get("message", "No new items."),
                       "duplicates": result.get("duplicates", [])}})
            return

        yield sse({"type": "result", "data": _finalize_success(result)})
    except (GeneratorExit, asyncio.CancelledError):
        # The client went away (closed the tab, navigated off, lost network).
        # Starlette stops consuming the generator, which lands here. Log it
        # and re-raise — the finally below does the actual killing, and
        # re-raising is required: swallowing GeneratorExit corrupts the
        # generator protocol and asyncio will complain loudly.
        logger.info("streamed pipeline run %s abandoned by client — killing subprocess", run_id)
        raise
    finally:
        # Runs on EVERY exit path: normal completion, error return, timeout,
        # and client disconnect. Killing an already-exited process is a
        # no-op, so this is safe to do unconditionally rather than trying to
        # work out whether we got far enough to need it.
        if stdout_task is not None and not stdout_task.done():
            stdout_task.cancel()
            try:
                await stdout_task
            except (asyncio.CancelledError, Exception):
                pass
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass  # already reaped between the check and the kill
            except Exception:
                logger.exception("failed to kill pipeline subprocess (run %s)", run_id)
        try:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass
        await release()


def _write_run_config(req: GenerateRequest, workdir: Path) -> Path:
    """Per-request config.json: defaults + the user's pricing/site overrides."""
    cfg: dict = {"supplier": {"seller_id": (req.seller or "").strip()}}
    if req.pricing:
        allowed = {"source_buffer", "price_offset", "ad_rate",
                   "marketplace_fee", "other_deduction", "target_profit",
                   "multiplier"}
        pricing_cfg = {k: float(v) for k, v in req.pricing.items()
                       if k in allowed}
        strategy = str(req.pricing.get("strategy", "")).lower()
        if strategy in ("multiplier", "formula", "auto"):
            pricing_cfg["strategy"] = strategy
        cfg["pricing"] = pricing_cfg
    store_cfg: dict = {}
    if req.site_id:
        store_cfg["site_id"] = req.site_id
    if req.marketplace:
        store_cfg["marketplace"] = req.marketplace
    if req.country:
        store_cfg["country"] = req.country
    if req.currency:
        store_cfg["currency"] = req.currency
    if store_cfg:
        cfg["store"] = store_cfg
    if req.shipping:
        service = str(req.shipping.get("service", "")).strip()
        if service:
            cfg["shipping"] = {"service": service}
    if req.returns:
        r = req.returns
        returns_cfg: dict = {
            "accepted": "ReturnsAccepted" if r.get("accepted", True) else "ReturnsNotAccepted",
        }
        within = str(r.get("within", "")).strip()
        if within in ("Days_14", "Days_30", "Days_60"):
            returns_cfg["within"] = within
        paid_by = str(r.get("paid_by", "")).strip()
        if paid_by in ("Seller", "Buyer"):
            returns_cfg["paid_by"] = paid_by
        cfg["returns"] = returns_cfg
    if req.category_map:
        # Keys aren't trusted to already be clean — same defensive
        # str()/strip() treatment as the rest of this function's overrides.
        keyword_map = {
            str(k).strip(): str(v).strip()
            for k, v in req.category_map.items()
            if str(k).strip() and str(v).strip()
        }
        if keyword_map:
            cfg["categories"] = {"keyword_map": keyword_map}
    cfg_path = workdir / "config.json"
    cfg_path.write_text(json.dumps(cfg))
    return cfg_path


def _build_cmd(req: GenerateRequest, account_id: str, item_ids: list[str],
               workdir: Path, cfg_path: Path, *, events: bool) -> tuple[list[str], int]:
    """Build the main.py subprocess argv shared by the blocking and
    streaming generation paths. Returns (cmd, max_items)."""
    max_items = min(req.max_items, MAX_ITEMS_CAP)
    cmd = [
        sys.executable, str(CORE / "main.py"),
        "--condition", req.condition,
        "--config", str(cfg_path),
        "--quantity", str(req.quantity),
        "--max-items", str(max_items),
        "--location", req.location,
        "--postal", req.postal,
        "--dispatch", str(req.dispatch),
        "--output-dir", str(workdir),
        "--events" if events else "--json",
    ]
    if item_ids:
        # Direct-listing mode: exact item numbers, no search. Trim to
        # the same per-request cap the search path honours.
        cmd += ["--item-ids", ",".join(item_ids[:max_items])]
    if (req.keyword or "").strip():
        cmd += ["--keyword", req.keyword.strip()]
    if (req.seller or "").strip():
        cmd += ["--seller", req.seller.strip()]
    if req.min_price is not None:
        cmd += ["--min-price", str(req.min_price)]
    if req.max_price is not None:
        cmd += ["--max-price", str(req.max_price)]
    if account_id:
        cmd += ["--account-id", account_id]

    cmd += ["--pricing-mode", req.pricing_mode]
    if req.manual_prices:
        cmd += ["--manual-prices", json.dumps(req.manual_prices)]
    if req.bulk_adjust_pct is not None:
        cmd += ["--bulk-adjust-pct", str(req.bulk_adjust_pct)]
    if req.round_99:
        cmd += ["--round-99"]
    if req.price_floor is not None:
        cmd += ["--price-floor", str(req.price_floor)]
    if req.price_ceiling is not None:
        cmd += ["--price-ceiling", str(req.price_ceiling)]
    if req.locked_items:
        cmd += ["--locked-items", ",".join(req.locked_items)]
    if req.allow_duplicates:
        keep = [i.strip() for i in req.allow_duplicates
                if _ITEM_ID_RE.match(str(i).strip())]
        if keep:
            cmd += ["--allow-duplicates", ",".join(keep)]

    if req.description_theme:
        cmd += ["--desc-theme", req.description_theme]
    if req.description_colors:
        # Only pass through the recognised hex overrides.
        allowed_keys = {"background", "text", "accent"}
        colors = {k: str(v) for k, v in req.description_colors.items()
                  if k in allowed_keys and _HEX_RE.match(str(v))}
        if colors:
            cmd += ["--desc-colors", json.dumps(colors)]

    return cmd, max_items


def _finalize_success(result: dict) -> dict:
    """Shared shaping of a successful pipeline result for both the
    blocking and streaming endpoints — attaches CSV file contents so the
    browser can download them."""
    def read(p: str | None) -> str | None:
        try:
            return Path(p).read_text(encoding="utf-8-sig") if p else None
        except Exception:
            return None

    return {
        "status": "success",
        "rows": result.get("rows", 0),
        "total_value": result.get("total_value", 0),
        "keyword": result.get("keyword"),
        "supplier": result.get("supplier"),
        "validation": result.get("validation"),
        "pricing_summary": result.get("pricing_summary"),
        "duplicates": result.get("duplicates", []),
        "listings": result.get("listings", []),
        "ebay_csv": {
            "filename": Path(result["ebay_csv"]).name if result.get("ebay_csv") else None,
            "content": read(result.get("ebay_csv")),
            "size_bytes": Path(result["ebay_csv"]).stat().st_size if result.get("ebay_csv") and Path(result["ebay_csv"]).exists() else None,
        },
        "tracking_csv": {
            "filename": Path(result["tracking_csv"]).name if result.get("tracking_csv") else None,
            "content": read(result.get("tracking_csv")),
        },
    }


def _run_generation(req: GenerateRequest, account_id: str, item_ids: list[str]) -> dict:
    """Blocking pipeline run — executed off the event loop via to_thread."""
    run_id = uuid.uuid4().hex[:12]
    workdir = Path(tempfile.gettempdir()) / f"listjet_{run_id}"
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        cfg_path = _write_run_config(req, workdir)
        cmd, max_items = _build_cmd(req, account_id, item_ids, workdir, cfg_path, events=False)

        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=TIMEOUT_S, cwd=str(CORE),
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Generation timed out — try fewer items")

        # main.py prints one JSON object to stdout in --json mode. Never
        # forward raw stdout/stderr to the client — it can contain file
        # paths, stack traces, or other internals. Log it server-side and
        # surface a clean, generic message instead.
        try:
            result = json.loads(proc.stdout.strip().splitlines()[-1])
        except Exception:
            report_error(
                "pipeline run produced no parseable JSON",
                run_id=run_id,
                exit_code=proc.returncode,
                stdout_bytes=len(proc.stdout),
                stdout_tail=proc.stdout[-2000:],
                stderr_tail=proc.stderr[-2000:],
            )
            raise HTTPException(
                500, "Something went wrong while generating your listings. "
                "Please try again — if this keeps happening, contact support."
            )

        status = result.get("status")
        if status == "quota_exhausted":
            raise HTTPException(429, {"code": "EBAY_DAILY_LIMIT_EXCEEDED", "message": "; ".join(result.get("errors", ["eBay daily call limit reached"])), "quota_status": "unknown"})
        if status == "auth_error":
            logger.error("pipeline run %s auth error: %s", run_id, result.get("errors"))
            raise HTTPException(
                503, "The listing service is temporarily unavailable. Please try again shortly."
            )
        if status == "error":
            errors = result.get("errors") or ["unknown error"]
            logger.warning("pipeline run %s error: %s", run_id, errors)
            # These are input-validation-shaped errors raised deliberately by
            # the pipeline (bad location, bad postal code, etc.) — safe to
            # show verbatim, unlike an uncaught exception.
            raise HTTPException(422, "; ".join(str(e) for e in errors)[:500])
        if status == "empty":
            return {"status": "empty", "message": result.get("message", "No new items."),
                    "duplicates": result.get("duplicates", [])}

        return _finalize_success(result)
    finally:
        # Best-effort cleanup — the CSV contents are already read into the
        # response above, so the temp workdir is no longer needed. Ignore
        # errors (e.g. read-only filesystem) rather than fail the request.
        try:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass
