"""
auth.py — eBay OAuth Token Manager
====================================
Single responsibility: return a valid eBay Bearer token.

Public API
----------
    get_token() -> str
        Returns a cached token if still valid, fetches a new one otherwise.
        Raises SystemExit on authentication failure so the caller never
        receives an empty or invalid token silently.

Internal flow
-------------
    1. If EBAY_DIRECT_TOKEN is set in config.py, return it immediately.
       (No OAuth call needed — the hardcoded token is used as-is.)
    2. Otherwise, check the in-memory cache (_cache dict).
       If the cached token is still valid (with a 120-second safety margin),
       return it without making a network call.
    3. If expired or missing, call the eBay OAuth /identity/v1/oauth2/token
       endpoint using Client Credentials grant with EBAY_APP_ID + EBAY_CERT_ID.
    4. Store the new token and its expiry time in _cache.
    5. Return the new token.

Dependencies
------------
    config.py   — EBAY_APP_ID, EBAY_CERT_ID, EBAY_DIRECT_TOKEN, OAUTH_URL
    requests    — HTTP client (pip install requests)
"""

import base64
import sys
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config


# ── In-memory token cache ────────────────────────────────────────────────────
# Shared across all calls within a single process run.
# Keys:
#   "token"  — the Bearer token string (str)
#   "expiry" — Unix timestamp when the token expires (float)
_cache: dict = {"token": None, "expiry": 0.0}


# ── Retry-enabled HTTP session ────────────────────────────────────────────────
def _make_session() -> requests.Session:
    """Create a requests.Session with automatic retry on transient errors."""
    session = requests.Session()
    retry = Retry(
        total=5,
        backoff_factor=1.5,
        status_forcelist=[408, 429, 500, 502, 503, 504],
        allowed_methods=["POST"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


_session: requests.Session = _make_session()


# ── Public API ────────────────────────────────────────────────────────────────
def get_token() -> str:
    """
    Return a valid eBay Bearer token.

    If EBAY_DIRECT_TOKEN is set in config.py, it is returned immediately
    without any network call or expiry check.

    Otherwise, the cached token is returned if still valid.
    A new token is fetched when the cache is empty or within 120 seconds
    of expiring.

    Returns
    -------
    str
        A valid eBay access token, ready to use in an
        Authorization: Bearer <token> header.

    Raises
    ------
    SystemExit
        If credentials are missing or the OAuth call fails.
    """
    # ── Fast path: hardcoded token takes priority ────────────────────────────
    if config.EBAY_DIRECT_TOKEN:
        return config.EBAY_DIRECT_TOKEN

    # ── Check cache ──────────────────────────────────────────────────────────
    now = time.time()
    if _cache["token"] and now < _cache["expiry"] - 120:
        return _cache["token"]

    # ── Validate credentials before hitting the network ──────────────────────
    if not config.EBAY_APP_ID or config.EBAY_APP_ID == "YOUR_APP_ID_HERE":
        print(
            "\n[auth] ERROR: EBAY_APP_ID is not set in config.py.\n"
            "  Either set EBAY_DIRECT_TOKEN or fill in EBAY_APP_ID + EBAY_CERT_ID."
        )
        sys.exit(1)

    if not config.EBAY_CERT_ID or config.EBAY_CERT_ID == "YOUR_CERT_ID_HERE":
        print(
            "\n[auth] ERROR: EBAY_CERT_ID is not set in config.py.\n"
            "  Either set EBAY_DIRECT_TOKEN or fill in EBAY_APP_ID + EBAY_CERT_ID."
        )
        sys.exit(1)

    # ── Fetch new token from eBay OAuth endpoint ─────────────────────────────
    credentials = base64.b64encode(
        f"{config.EBAY_APP_ID}:{config.EBAY_CERT_ID}".encode()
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
        print(f"\n[auth] ERROR: Network error calling eBay OAuth: {exc}")
        sys.exit(1)

    if response.status_code != 200:
        print(
            f"\n[auth] ERROR: eBay OAuth returned HTTP {response.status_code}.\n"
            f"  Response: {response.text[:400]}"
        )
        sys.exit(1)

    data = response.json()

    if "access_token" not in data:
        print(
            f"\n[auth] ERROR: eBay OAuth response missing 'access_token'.\n"
            f"  Response: {data}"
        )
        sys.exit(1)

    # ── Store in cache ────────────────────────────────────────────────────────
    _cache["token"] = data["access_token"]
    _cache["expiry"] = now + int(data.get("expires_in", 7200))

    expires_in_min = int(data.get("expires_in", 0)) // 60
    print(f"[auth] New token fetched. Expires in ~{expires_in_min} minutes.")

    return _cache["token"]


def clear_cache() -> None:
    """
    Invalidate the cached token.

    Useful in tests or when you want to force a fresh OAuth call.
    """
    _cache["token"] = None
    _cache["expiry"] = 0.0