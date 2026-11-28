"""
dedupe.py — Seen-items registry for eBay lister v6
====================================================
Solves the core problem: never generate a listing for an item
that has already been listed or processed.

Storage backend: Supabase Postgres (via the REST API), NOT local disk
------------------------------------------------------------------------
This used to be a local SQLite file (seen_items.db) sitting next to this
script. That broke in production: the API runs on Render's free tier,
which has an EPHEMERAL filesystem — every redeploy wipes local files, so
every customer's "already listed" history silently reset to zero on every
ship. Postgres (the same Supabase project the web app already uses for
everything else) survives deploys, so this is now the source of truth.

Performance: batched, not per-item
-----------------------------------
main.py calls is_seen() once per candidate item in a loop — for a 200-item
batch that's 200 lookups per run. Doing each as its own network round trip
would make every generation noticeably slower. Instead, the FIRST call for
a given account_id in a process lifetime fetches that account's entire
seen-set in ONE request and caches it in memory; every subsequent is_seen()
/ get_record() call for that account is a plain dict lookup — zero network
cost. Since server.py runs main.py as a fresh subprocess per generation,
this cache is naturally scoped to exactly one run — never stale, never
shared across customers.

Writes (mark_seen) are also batched: new rows are queued in memory and
flushed to Postgres in one bulk upsert, rather than one write per item.
Two flush points bound how much could be lost if a run crashes instead of
exiting normally:
  1. Every FLUSH_EVERY marks, as a safety net during a long run.
  2. update_stats() — already called by main.py at every normal exit path
     (empty result, empty build, success), so no changes to main.py were
     needed to wire this in.

Schema (see supabase-migration-dedupe-registry.sql)
----------------------------------------------------
  dedupe_seen_items table:
    account_id      text NOT NULL DEFAULT ''
    seller_item_id  text NOT NULL
    first_seen      timestamptz NOT NULL DEFAULT now()
    sku             text NOT NULL DEFAULT ''
    title           text NOT NULL DEFAULT ''
    our_price       numeric NOT NULL DEFAULT 0
    ebay_item_num   text NOT NULL DEFAULT ''
    PRIMARY KEY (account_id, seller_item_id)

Public API  (unchanged from the SQLite version — no callers need to change)
----------
  is_seen(seller_item_id, account_id="")                    -> bool
  mark_seen(seller_item_id, account_id="", meta=None)        -> None
  add_ebay_item_num(seller_item_id, ebay_item_num, account_id="") -> None
  seen_count(account_id=None)                                -> int
  all_seen_ids(account_id="")                                -> set[str]
  get_record(seller_item_id, account_id="")                  -> dict
  update_stats()                                             -> None
  load()                                                     -> None  (no-op)
  save()                                                      -> None  (no-op)
  reset(confirm=False)                                       -> None

Env vars required
------------------
  SUPABASE_URL               — same project the web app uses
  SUPABASE_SERVICE_ROLE_KEY  — bypasses RLS; this is a trusted backend
                                service, never exposed to a browser

If either is missing, dedupe fails OPEN (never blocks generation) rather
than crashing the pipeline — every item is treated as "not seen before"
and a warning is logged. That's a deliberate choice: a missing credential
should degrade to "dedupe temporarily unavailable", not "nobody can
generate listings".
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from typing import Optional

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
_TABLE = "dedupe_seen_items"
_REST_URL = f"{SUPABASE_URL}/rest/v1/{_TABLE}"

_HEADERS = {
    "apikey": SUPABASE_SERVICE_ROLE_KEY,
    "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    "Content-Type": "application/json",
}

# Flush queued writes at least this often during a long run, so a crash
# mid-batch loses at most this many marks instead of the whole run.
FLUSH_EVERY = 20

# How long a cached account is trusted before re-fetching. main.py runs as
# a fresh subprocess per generation (finishes well under this), so it only
# ever pays for one fetch. server.py itself also calls get_record()
# directly for the single-item preview endpoint — and unlike main.py, it's
# a long-lived process, so without a TTL its cache could go stale for as
# long as the server stays up. 30s bounds that staleness while still
# batching a burst of preview calls (e.g. pasting a list of item numbers)
# into one round trip instead of one per item.
CACHE_TTL_SECONDS = 30

_lock = threading.Lock()
# {account_id: {SELLER_ITEM_ID: record_dict}} — populated lazily, one bulk
# fetch per account, refreshed after CACHE_TTL_SECONDS.
_cache: dict[str, dict[str, dict]] = {}
_cache_loaded_at: dict[str, float] = {}
# {account_id: [record_dict, ...]} — marks not yet written to Postgres.
_pending: dict[str, list[dict]] = {}
_configured = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)


def _configured_or_warn() -> bool:
    if _configured:
        return True
    print("  [DEDUPE] WARNING: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set — "
          "duplicate detection is disabled for this run (every item will be "
          "treated as new).")
    return False


def _key(seller_item_id: str) -> str:
    """Normalise a Seller Item ID to upper-case with whitespace stripped."""
    return str(seller_item_id).strip().upper()


def _acct(account_id: Optional[str]) -> str:
    """Normalise an account id the same way across every call site."""
    return str(account_id or "").strip()


def _now() -> str:
    """Current UTC time as an ISO-8601 string, for the first_seen column."""
    return datetime.now(timezone.utc).isoformat()


# ════════════════════════════════════════════════════════════════════
#  CACHE / FETCH
# ════════════════════════════════════════════════════════════════════

def _load_account(account_id: str) -> dict[str, dict]:
    """Return this account's seen-set as {SELLER_ITEM_ID: record}, fetching
    (or re-fetching, past CACHE_TTL_SECONDS) at most once per window.
    Any not-yet-flushed marks are re-merged in after a refresh so a slow
    run spanning the TTL never "forgets" something it marked seen earlier
    in the same run."""
    age = time.monotonic() - _cache_loaded_at.get(account_id, -1e9)
    if account_id in _cache and age < CACHE_TTL_SECONDS:
        return _cache[account_id]
    with _lock:
        age = time.monotonic() - _cache_loaded_at.get(account_id, -1e9)
        if account_id in _cache and age < CACHE_TTL_SECONDS:
            return _cache[account_id]  # another thread refreshed it already
        if not _configured_or_warn():
            _cache[account_id] = {}
            _cache_loaded_at[account_id] = time.monotonic()
            return _cache[account_id]
        try:
            resp = requests.get(
                _REST_URL,
                headers=_HEADERS,
                params={"account_id": f"eq.{account_id}", "select": "*"},
                timeout=15,
            )
            resp.raise_for_status()
            rows = resp.json()
            fresh = {r["seller_item_id"]: r for r in rows}
            # Re-apply anything marked seen this run but not flushed yet —
            # it isn't in Postgres yet, so the fetch above wouldn't include
            # it; without this it would briefly vanish from is_seen().
            for rec in _pending.get(account_id, []):
                fresh.setdefault(rec["seller_item_id"], rec)
            _cache[account_id] = fresh
            _cache_loaded_at[account_id] = time.monotonic()
        except (requests.RequestException, ValueError) as exc:
            # Fail open — a network hiccup shouldn't block generation. Keep
            # serving the previous cache if we had one rather than dropping
            # to empty (which would look like every item is suddenly new).
            print(f"  [DEDUPE] WARNING: could not refresh registry for account "
                  f"'{account_id or '(default)'}' — using last-known data. "
                  f"({exc})")
            _cache.setdefault(account_id, {})
            _cache_loaded_at[account_id] = time.monotonic()
    return _cache[account_id]


def _flush_account(account_id: str) -> None:
    """Write every pending mark for this account to Postgres in one bulk
    upsert. Safe to call with nothing pending (no-op)."""
    rows = _pending.get(account_id)
    if not rows or not _configured:
        return
    try:
        resp = requests.post(
            _REST_URL,
            headers={**_HEADERS, "Prefer": "resolution=ignore-duplicates,return=minimal"},
            json=rows,
            timeout=20,
        )
        resp.raise_for_status()
        _pending[account_id] = []
    except requests.RequestException as exc:
        # Leave rows queued — the next flush (or update_stats() at the end
        # of the run) will retry them. Worst case on a persistent outage:
        # this run's new marks never save, which only means those specific
        # items might be offered again next time — never a crash, never a
        # false "already listed".
        print(f"  [DEDUPE] WARNING: failed to save {len(rows)} seen item(s) "
              f"for account '{account_id or '(default)'}' — will retry. ({exc})")


def flush_all() -> None:
    """Flush every account with pending writes. Called by update_stats(),
    which main.py already invokes at every normal exit path."""
    for account_id in list(_pending.keys()):
        _flush_account(account_id)


# ════════════════════════════════════════════════════════════════════
#  PUBLIC API
# ════════════════════════════════════════════════════════════════════

def is_seen(seller_item_id: str, account_id: str = "") -> bool:
    """
    Return True if this Seller Item ID has already been processed for the
    given account.

    Parameters
    ----------
    seller_item_id : str
        Whitespace is stripped; comparison is case-insensitive (stored upper).
    account_id : str, optional
        Scopes the lookup to one customer/account. Leave blank for the
        legacy single-tenant/global scope (CLI usage). In the live
        multi-tenant service this MUST be passed — otherwise one
        customer's search permanently blocks the same item for every
        other customer.
    """
    return _key(seller_item_id) in _load_account(_acct(account_id))


def mark_seen(seller_item_id: str, account_id: str = "", meta: dict = None, state: str = "previewed") -> None:
    """
    Record a Seller Item ID as processed for the given account.

    If the (account_id, seller_item_id) pair is already recorded this is a
    no-op — first_seen is never overwritten (matches the previous SQLite
    "INSERT OR IGNORE" behaviour via the upsert's ignore-duplicates mode).

    Parameters
    ----------
    seller_item_id : str
    account_id : str, optional
        See is_seen() — must match what was passed to is_seen() for the
        same customer, or dedupe silently stops working for them.
    meta : dict, optional
        Accepted keys (all optional): sku, title, our_price.
    """
    acct = _acct(account_id)
    key = _key(seller_item_id)
    cache = _load_account(acct)
    if key in cache:
        return  # already recorded — don't touch first_seen

    if state not in {"previewed", "rejected"}:
        raise ValueError("Invalid generation lifecycle state")
    meta = meta or {}
    record = {
        "account_id": acct,
        "seller_item_id": key,
        "first_seen": _now(),
        "state": state,
        "updated_at": _now(),
        "sku": str(meta.get("sku", "")).strip(),
        "title": str(meta.get("title", "")).strip()[:120],
        "our_price": float(meta.get("our_price", 0.0) or 0.0),
        "ebay_item_num": "",
    }
    cache[key] = record  # visible to is_seen()/get_record() immediately
    _pending.setdefault(acct, []).append(record)
    if len(_pending[acct]) >= FLUSH_EVERY:
        _flush_account(acct)


def add_ebay_item_num(seller_item_id: str, ebay_item_num: str, account_id: str = "") -> None:
    """
    Store the live eBay Item Number for an already-recorded Seller Item ID.
    Called by merge.py after upload confirmation (a standalone CLI tool,
    not part of the live web-triggered pipeline).
    """
    acct = _acct(account_id)
    key = _key(seller_item_id)
    if not _configured_or_warn():
        return
    try:
        resp = requests.patch(
            _REST_URL,
            headers={**_HEADERS, "Prefer": "return=representation"},
            params={"account_id": f"eq.{acct}", "seller_item_id": f"eq.{key}"},
            json={"ebay_item_num": str(ebay_item_num).strip()},
            timeout=15,
        )
        resp.raise_for_status()
        if not resp.json():
            print(f"  [DEDUPE] Warning: {key} not in database — can't store eBay item num.")
        elif acct in _cache and key in _cache[acct]:
            _cache[acct][key]["ebay_item_num"] = str(ebay_item_num).strip()
    except requests.RequestException as exc:
        print(f"  [DEDUPE] WARNING: could not store eBay item num for {key}: {exc}")


def seen_count(account_id: Optional[str] = None) -> int:
    """
    Return the number of Seller Item IDs recorded.

    Pass account_id to scope the count to one customer; omit it (default)
    for the total across every account (an operational stat, not used for
    per-customer logic).
    """
    if not _configured_or_warn():
        return sum(len(v) for v in _cache.values())
    try:
        params = {"select": "seller_item_id"}
        if account_id is not None:
            params["account_id"] = f"eq.{_acct(account_id)}"
        resp = requests.head(
            _REST_URL,
            headers={**_HEADERS, "Prefer": "count=exact"},
            params=params,
            timeout=15,
        )
        resp.raise_for_status()
        # Supabase returns the exact count in Content-Range, e.g. "0-0/42".
        content_range = resp.headers.get("content-range", "")
        return int(content_range.split("/")[-1]) if "/" in content_range else 0
    except (requests.RequestException, ValueError):
        return sum(len(v) for v in _cache.values())


def all_seen_ids(account_id: str = "") -> set:
    """Return every recorded Seller Item ID (upper-cased) for one account."""
    return set(_load_account(_acct(account_id)).keys())


def get_record(seller_item_id: str, account_id: str = "") -> dict:
    """Return the full record for a Seller Item ID, or {} if not found."""
    record = _load_account(_acct(account_id)).get(_key(seller_item_id), {})
    if not record:
        return {}
    return {**record, "state": record.get("state") or "legacy_processed", "updated_at": record.get("updated_at") or record.get("first_seen", "")}


def update_stats() -> None:
    """
    Flush every pending write for this run to Postgres, then log a summary.

    main.py already calls this once at the end of every run (success,
    empty-search, and empty-build paths all reach it) — that existing call
    site is what makes this the natural place to guarantee a flush without
    needing any changes to main.py.
    """
    flush_all()
    count = seen_count()
    print(f"  [DEDUPE] Run complete — {count} total item(s) in the registry.")


def reset(confirm: bool = False) -> None:
    """
    Wipe ALL seen records for every account. Admin/CLI use only — never
    called from the live web-triggered pipeline. Requires confirm=True.
    """
    if not confirm:
        print("  [DEDUPE] reset() requires confirm=True. Nothing wiped.")
        return
    if not _configured_or_warn():
        return
    try:
        # PostgREST requires a filter on delete — "not.is.null" matches
        # every row since account_id is NOT NULL by schema.
        resp = requests.delete(
            _REST_URL,
            headers=_HEADERS,
            params={"account_id": "not.is.null"},
            timeout=30,
        )
        resp.raise_for_status()
        _cache.clear()
        _pending.clear()
        print("  [DEDUPE] Registry has been reset.")
    except requests.RequestException as exc:
        print(f"  [DEDUPE] WARNING: reset failed: {exc}")


# ── Compatibility stubs (callers that call load() / save() still work) ──────

def load() -> None:
    """Compatibility stub — accounts are fetched lazily on first use. No-op."""
    pass


def save() -> None:
    """Compatibility stub — writes are flushed by update_stats(). No-op."""
    pass
