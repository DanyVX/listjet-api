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
from pathlib import Path
from dotenv import load_dotenv

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()

logger = logging.getLogger("listjet.server")
logging.basicConfig(level=logging.INFO)

HERE = Path(__file__).parent
CORE = HERE / "core"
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
MAX_ITEMS_CAP = int(os.getenv("LISTJET_MAX_ITEMS", "100"))
TIMEOUT_S = int(os.getenv("LISTJET_TIMEOUT", "300"))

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

app = FastAPI(title="ListJet API", version="1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("LISTJET_CORS", "*").split(","),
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
    item_ids: list[str] | None = Field(default=None, max_length=200)
    min_price: float | None = Field(default=None, ge=0)
    max_price: float | None = Field(default=None, ge=0)
    condition: str = Field(default="ANY", pattern="^(ANY|NEW|USED)$")
    quantity: int = Field(default=1, ge=1, le=999)
    max_items: int = Field(default=25, ge=1, le=1000)
    location: str = Field(min_length=4, max_length=60)   # "City,ST"
    postal: str = Field(pattern=r"^\d{5}$")
    dispatch: int = Field(default=3, ge=0, le=30)
    # Optional pricing overrides (else config defaults apply)
    pricing: dict | None = None
    # Optional store/site override: "US" or "eBayMotors"
    site_id: str | None = Field(default=None, pattern="^(US|eBayMotors)$")
    # Opaque per-customer identifier (the web app's Supabase user id).
    # Used to scope the "seen items" dedupe registry so one customer's
    # search doesn't silently mark items as unavailable for another
    # customer sourcing the same supplier/keyword. Optional so the CLI /
    # single-tenant deployments keep working without it.
    account_id: str | None = Field(default=None, max_length=128)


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


@app.get("/health")
def health():
    return {"ok": True, "creds": _has_ebay_creds()}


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
    return {
        "ok": True,
        "item_id": req.item_id,
        "title": (detail.get("title") or "")[:120],
        "price": price.get("value"),
        "currency": price.get("currency", "USD"),
        "image": (detail.get("image") or {}).get("imageUrl", ""),
        "seller": (detail.get("seller") or {}).get("username", ""),
        # Warn at add-time instead of surprising the user at generate-time.
        "already_listed": _dedupe.is_seen(req.item_id, account_id=account_id),
    }


@app.post("/generate")
async def generate(req: GenerateRequest, x_api_key: str = Header(default="")):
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


def _run_generation(req: GenerateRequest, account_id: str, item_ids: list[str]) -> dict:
    """Blocking pipeline run — executed off the event loop via to_thread."""
    run_id = uuid.uuid4().hex[:12]
    workdir = Path(tempfile.gettempdir()) / f"listjet_{run_id}"
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        # Per-request config: defaults + user's pricing/site overrides
        cfg: dict = {"supplier": {"seller_id": (req.seller or "").strip()}}
        if req.pricing:
            allowed = {"source_buffer", "price_offset", "ad_rate",
                       "marketplace_fee", "other_deduction", "target_profit"}
            cfg["pricing"] = {k: float(v) for k, v in req.pricing.items()
                              if k in allowed}
        if req.site_id:
            cfg["store"] = {"site_id": req.site_id}
        cfg_path = workdir / "config.json"
        cfg_path.write_text(json.dumps(cfg))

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
            "--json",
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
            logger.error(
                "pipeline run %s produced no parseable JSON (exit=%s)\nstdout: %s\nstderr: %s",
                run_id, proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:],
            )
            raise HTTPException(
                500, "Something went wrong while generating your listings. "
                "Please try again — if this keeps happening, contact support."
            )

        status = result.get("status")
        if status == "quota_exhausted":
            raise HTTPException(429, "; ".join(result.get("errors", ["eBay daily call limit reached"])))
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
            return {"status": "empty", "message": result.get("message", "No new items.")}

        # Attach CSV file contents so the browser can download them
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
            "ebay_csv": {
                "filename": Path(result["ebay_csv"]).name if result.get("ebay_csv") else None,
                "content": read(result.get("ebay_csv")),
            },
            "tracking_csv": {
                "filename": Path(result["tracking_csv"]).name if result.get("tracking_csv") else None,
                "content": read(result.get("tracking_csv")),
            },
        }
    finally:
        # Best-effort cleanup — the CSV contents are already read into the
        # response above, so the temp workdir is no longer needed. Ignore
        # errors (e.g. read-only filesystem) rather than fail the request.
        try:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass
