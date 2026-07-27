"""
auth.py — eBay OAuth Token Manager (multi-keyset)
====================================================
Single responsibility: return a valid eBay Bearer token, transparently
spreading calls across every configured keyset so the daily quota is
N keysets × per-app limit instead of just one app's limit.

Public API
----------
    get_token() -> str
        Picks the least-used keyset still under its daily cap, returns a
        cached token for it (fetching a fresh one if needed), and records
        one more call against that keyset. Raises EbayQuotaExhaustedError
        if every configured keyset has hit its daily limit.

Why usage is tracked in Postgres, not a local file
----------------------------------------------------
server.py runs each /generate request as a brand-new `python main.py`
subprocess (see server.py). An in-memory counter would reset on every
single request and could never coordinate keyset usage *across* requests
— every request would just re-pick keyset 0. This used to persist counts
to a local JSON file under a file lock, which broke on Render's free tier
(ephemeral filesystem — every redeploy wipes it, silently resetting usage
counts early). Counts now live in Postgres (the same Supabase project the
web app already uses), via a small atomic RPC function
(pick_and_record_keyset — see supabase-migration-dedupe-registry.sql) that
picks the least-used keyset under the cap and increments it in one
transaction, so concurrent subprocesses still can't double-count a call.

Internal flow
-------------
    1. If EBAY_DIRECT_TOKEN is set, return it immediately (no rotation —
       a hardcoded token implies a single manually-managed app).
    2. Otherwise, call the pick_and_record_keyset RPC: it picks the
       keyset with the lowest count that's still under
       config.EBAY_DAILY_CALL_LIMIT and increments it, atomically.
    3. Return a cached token for that keyset (a 2-hour eBay OAuth token),
       fetching a new one via Client Credentials grant if expired/missing.

If the Postgres credentials aren't configured or the call fails, keyset
selection falls back to keyset 0 (fails open, same "never block
generation over an internal accounting problem" principle as dedupe.py) —
logged loudly so it's visible in Render logs.

Dependencies
------------
    config.py   — EBAY_KEYSETS, EBAY_DAILY_CALL_LIMIT, EBAY_DIRECT_TOKEN,
                   OAUTH_URL
    requests    — HTTP client (pip install requests)

Env vars required
------------------
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY — same as dedupe.py
"""

import base64
import os
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config

_SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
_SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
_RPC_URL = f"{_SUPABASE_URL}/rest/v1/rpc/pick_and_record_keyset"
_USAGE_TABLE_URL = f"{_SUPABASE_URL}/rest/v1/ebay_keyset_usage"
_SUPABASE_HEADERS = {
    "apikey": _SUPABASE_KEY,
    "Authorization": f"Bearer {_SUPABASE_KEY}",
    "Content-Type": "application/json",
}


class EbayQuotaExhaustedError(RuntimeError):
    """Every configured eBay keyset has hit its daily call limit."""


class EbayAuthError(RuntimeError):
    """eBay OAuth credentials are missing or the token exchange failed.

    Raised instead of calling sys.exit() so callers running inside a
    subprocess (server.py -> main.py) can catch it, emit clean JSON, and
    exit with a controlled status code instead of dying with a bare
    traceback that main.py's --json mode can't capture.
    """


# ── In-memory token cache ────────────────────────────────────────────────────
# Keyed by keyset index. Shared across all calls within a single process run.
_token_cache: dict[int, dict] = {}

def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ── Retry-enabled HTTP session ────────────────────────────────────────────────
def _make_session() -> requests.Session:
    """Create a requests.Session with automatic retry on transient errors."""
    session = requests.Session()
    # Same reasoning as core/search.py's session: total=5/backoff_factor=1.5
    # backs off up to ~46.5s cumulative on a single OAuth token fetch. Only
    # paid once per keyset per process (not once per item), so lower blast
    # radius than search.py's — trimmed anyway for the same reason: a
    # transient eBay hiccup shouldn't be able to eat a meaningful slice of
    # the run's total time budget on its own.
    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[408, 429, 500, 502, 503, 504],
        allowed_methods=["POST"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


_session: requests.Session = _make_session()


# ── Usage tracking (shared across subprocesses via Postgres) ────────────────
def _select_and_record_keyset() -> int:
    """
    Pick the least-used keyset still under the daily cap, record one more
    call against it, and return its index. Delegates the whole
    pick-and-increment to a single atomic Postgres function so concurrent
    subprocesses (server.py spawns one per request) can't race and both
    grab the same "least used" slot.

    Falls back to keyset 0 if Postgres isn't configured or unreachable —
    an internal accounting hiccup should never block a customer's
    generation from running.
    """
    n = len(config.EBAY_KEYSETS)
    if not (_SUPABASE_URL and _SUPABASE_KEY):
        print("  [AUTH] WARNING: SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY not set — "
              "keyset rotation disabled, always using keyset 0.")
        return 0
    try:
        resp = requests.post(
            _RPC_URL,
            headers=_SUPABASE_HEADERS,
            json={
                "p_date": _today(),
                "p_n_keysets": n,
                "p_daily_limit": config.EBAY_DAILY_CALL_LIMIT,
            },
            timeout=10,
        )
        resp.raise_for_status()
        idx = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [AUTH] WARNING: keyset accounting unavailable, defaulting to "
              f"keyset 0 for this call. ({exc})")
        return 0

    if idx is None or idx < 0:
        raise EbayQuotaExhaustedError(
            f"All {n} eBay keyset(s) have reached the daily limit of "
            f"{config.EBAY_DAILY_CALL_LIMIT} calls. Quota resets at "
            "midnight UTC."
        )
    return idx


def usage_snapshot() -> dict:
    """Return today's per-keyset call counts, for a /health-style endpoint."""
    n = len(config.EBAY_KEYSETS)
    counts = {}
    if _SUPABASE_URL and _SUPABASE_KEY:
        try:
            resp = requests.get(
                _USAGE_TABLE_URL,
                headers=_SUPABASE_HEADERS,
                params={"usage_date": f"eq.{_today()}", "select": "keyset_index,calls"},
                timeout=10,
            )
            resp.raise_for_status()
            counts = {row["keyset_index"]: row["calls"] for row in resp.json()}
        except (requests.RequestException, ValueError) as exc:
            print(f"  [AUTH] WARNING: could not load usage snapshot: {exc}")
    return {
        "date": _today(),
        "limit_per_keyset": config.EBAY_DAILY_CALL_LIMIT,
        "keysets": [
            {"index": i, "calls_today": counts.get(i, 0)}
            for i in range(n)
        ],
    }


# ── Token fetch/cache (per keyset) ───────────────────────────────────────────
def _fetch_token(idx: int) -> str:
    now = time.time()
    cached = _token_cache.get(idx)
    if cached and now < cached["expiry"] - 120:
        return cached["token"]

    keyset = config.EBAY_KEYSETS[idx]
    credentials = base64.b64encode(
        f"{keyset['app_id']}:{keyset['cert_id']}".encode()
    ).decode()

    try:
        response = _session.post(
            config.OAUTH_URL,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {credentials}",
            },
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            },
            timeout=15,
        )
    except requests.exceptions.RequestException as exc:
        print(f"\n[auth] ERROR: Network error calling eBay OAuth (keyset {idx}): {exc}")
        raise EbayAuthError(
            "Could not reach eBay's authentication service. This is usually "
            "temporary — please try again in a moment."
        ) from exc

    if response.status_code != 200:
        print(
            f"\n[auth] ERROR: eBay OAuth returned HTTP {response.status_code} "
            f"(keyset {idx}).\n  Response: {response.text[:400]}"
        )
        raise EbayAuthError(
            "eBay rejected our authentication request. If this persists, the "
            "configured eBay API credentials may have expired or been revoked."
        )

    try:
        data = response.json()
    except ValueError as exc:
        print(f"\n[auth] ERROR: eBay OAuth returned non-JSON response (keyset {idx}).")
        raise EbayAuthError("eBay's authentication service returned an unexpected response.") from exc

    if "access_token" not in data:
        print(
            f"\n[auth] ERROR: eBay OAuth response missing 'access_token' "
            f"(keyset {idx}).\n  Response: {data}"
        )
        raise EbayAuthError("eBay's authentication service did not return a usable token.")

    _token_cache[idx] = {
        "token": data["access_token"],
        "expiry": now + int(data.get("expires_in", 7200)),
    }

    expires_in_min = int(data.get("expires_in", 0)) // 60
    print(f"[auth] New token fetched for keyset {idx}. Expires in ~{expires_in_min} minutes.")

    return _token_cache[idx]["token"]


# ── Public API ────────────────────────────────────────────────────────────────
def get_token() -> str:
    """
    Return a valid eBay Bearer token, rotated across configured keysets.

    Returns
    -------
    str
        A valid eBay access token, ready to use in an
        Authorization: Bearer <token> header.

    Raises
    ------
    SystemExit
        If credentials are missing or an OAuth call fails.
    EbayQuotaExhaustedError
        If every configured keyset has hit its daily call limit.
    """
    if config.EBAY_DIRECT_TOKEN:
        return config.EBAY_DIRECT_TOKEN

    if not config.EBAY_KEYSETS:
        print(
            "\n[auth] ERROR: No eBay keysets configured.\n"
            "  Set EBAY_APP_ID_1/EBAY_CERT_ID_1 (or EBAY_APP_ID/EBAY_CERT_ID) "
            "— see .env.example."
        )
        raise EbayAuthError(
            "The server has no eBay API credentials configured. Contact support."
        )

    idx = _select_and_record_keyset()
    return _fetch_token(idx)


def clear_cache() -> None:
    """
    Invalidate all cached tokens.

    Useful in tests or when you want to force fresh OAuth calls.
    """
    _token_cache.clear()
