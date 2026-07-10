"""
dedupe.py — Seen-items registry for eBay lister v6
====================================================
Solves the core problem: never generate a listing for an item
that has already been listed or processed.

Storage backend: SQLite  (seen_items.db, lives next to this script)

Why SQLite instead of seen_items.json
--------------------------------------
  • Atomic writes — a crash mid-save cannot corrupt the database.
    SQLite uses WAL (write-ahead log) so a partial write never leaves
    the file in a broken state. The old JSON version could be wiped to
    zero bytes by a power loss mid-write.
  • Safe on multiple machines — if you copy the .db file to a second
    machine, every write is still transactional.  Two processes can
    read simultaneously without blocking each other.
  • Scale — 100,000+ rows with instant is_seen() lookup via a PRIMARY KEY
    index. The JSON version had to load the entire file into RAM on every
    call and re-serialise it on every write. At 1,000 listings/day the
    JSON file grows into the megabyte range; SQLite handles millions of
    rows without any performance difference at human timescales.
  • No external dependencies — sqlite3 is part of Python's standard
    library on every platform (Windows, macOS, Linux).

Schema
------
  seen_items table:
    seller_item_id  TEXT  PRIMARY KEY   — carpartswholesale item ID (upper-cased)
    first_seen      TEXT  NOT NULL      — UTC timestamp, ISO-8601
    sku             TEXT  DEFAULT ''    — CustomLabel written into the CSV
    title           TEXT  DEFAULT ''    — listing title (truncated to 120 chars)
    our_price       REAL  DEFAULT 0.0   — the StartPrice written into the CSV
    ebay_item_num   TEXT  DEFAULT ''    — filled in by merge.py after upload

  runs table  (replaces the old "stats" block):
    id              INTEGER PRIMARY KEY AUTOINCREMENT
    run_at          TEXT    NOT NULL    — UTC timestamp of update_stats() call
    total_processed INTEGER NOT NULL   — snapshot of seen_items row count

Public API  (identical to the JSON version — no callers need to change)
----------
  is_seen(seller_item_id)                      → bool
  mark_seen(seller_item_id, meta=None)         → None
  add_ebay_item_num(seller_item_id, item_num)  → None
  seen_count()                                 → int
  all_seen_ids()                               → set[str]
  get_record(seller_item_id)                   → dict  (or {} if not found)
  update_stats()                               → None
  load()                                       → None  (kept for compatibility)
  save()                                       → None  (kept for compatibility)
  reset(confirm=False)                         → None

Migration
---------
  Run migrate_to_sqlite.py once to import your existing seen_items.json.
  After that, seen_items.json is no longer read or written.
"""

import os
import sqlite3
import threading
from datetime import datetime

# ── Database path (same folder as this script) ───────────────────────────────
_HERE   = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(_HERE, "seen_items.db")

# ── Thread-local connection (one connection per thread, safe for multi-thread) ─
_local = threading.local()


# ════════════════════════════════════════════════════════════════════
#  CONNECTION + SCHEMA
# ════════════════════════════════════════════════════════════════════

def _conn() -> sqlite3.Connection:
    """
    Return a thread-local SQLite connection, creating it if needed.

    WAL mode is enabled so concurrent readers never block each other and
    a writer never blocks readers.  foreign_keys is on for correctness.
    """
    if not getattr(_local, "conn", None):
        con = sqlite3.connect(DB_FILE, check_same_thread=False)
        con.row_factory = sqlite3.Row          # rows act like dicts
        con.execute("PRAGMA journal_mode=WAL") # crash-safe writes
        con.execute("PRAGMA synchronous=NORMAL")  # safe + fast
        con.execute("PRAGMA foreign_keys=ON")
        _local.conn = con
        _init_schema(con)
    return _local.conn


def _init_schema(con: sqlite3.Connection) -> None:
    """Create tables if they don't exist yet. Safe to call on every startup."""
    con.executescript("""
        CREATE TABLE IF NOT EXISTS seen_items (
            account_id      TEXT NOT NULL DEFAULT '',
            seller_item_id  TEXT NOT NULL,
            first_seen      TEXT NOT NULL,
            sku             TEXT NOT NULL DEFAULT '',
            title           TEXT NOT NULL DEFAULT '',
            our_price       REAL NOT NULL DEFAULT 0.0,
            ebay_item_num   TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (account_id, seller_item_id)
        );

        CREATE TABLE IF NOT EXISTS runs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at          TEXT    NOT NULL,
            total_processed INTEGER NOT NULL DEFAULT 0
        );
    """)
    con.commit()
    _migrate_legacy_schema(con)


def _migrate_legacy_schema(con: sqlite3.Connection) -> None:
    """
    Upgrade a pre-multi-tenant database — where `seller_item_id` alone was
    the PRIMARY KEY — to the (account_id, seller_item_id) composite key.

    Why this matters: without an account_id, "seen" is a single GLOBAL set.
    In a multi-tenant SaaS, that means the first paying customer who
    searches a given supplier+keyword permanently exhausts it for every
    other customer, who then silently get "no new items" for a supplier
    they've never touched. Existing rows are preserved under
    account_id='' (the same behaviour they always had), so nothing
    previously marked seen becomes visible again — this only changes
    behaviour for rows written *after* the migration.

    Idempotent — a no-op once the table already has account_id.
    """
    cols = {row[1] for row in con.execute("PRAGMA table_info(seen_items)").fetchall()}
    if "account_id" in cols:
        return
    con.executescript("""
        ALTER TABLE seen_items RENAME TO seen_items_legacy;
        CREATE TABLE seen_items (
            account_id      TEXT NOT NULL DEFAULT '',
            seller_item_id  TEXT NOT NULL,
            first_seen      TEXT NOT NULL,
            sku             TEXT NOT NULL DEFAULT '',
            title           TEXT NOT NULL DEFAULT '',
            our_price       REAL NOT NULL DEFAULT 0.0,
            ebay_item_num   TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (account_id, seller_item_id)
        );
        INSERT INTO seen_items
            (account_id, seller_item_id, first_seen, sku, title, our_price, ebay_item_num)
        SELECT '', seller_item_id, first_seen, sku, title, our_price, ebay_item_num
        FROM seen_items_legacy;
        DROP TABLE seen_items_legacy;
    """)
    con.commit()
    print("  [DEDUPE] Migrated seen_items to the per-account schema "
          "(existing rows kept under the shared/global scope).")


# ════════════════════════════════════════════════════════════════════
#  PUBLIC API
# ════════════════════════════════════════════════════════════════════

def is_seen(seller_item_id: str, account_id: str = "") -> bool:
    """
    Return True if this Seller Item ID has already been processed for the
    given account.

    Lookup is a single indexed PRIMARY KEY read — O(log n) regardless of
    how many rows are in the database.

    Parameters
    ----------
    seller_item_id : str
        Whitespace is stripped; comparison is case-insensitive (stored upper).
    account_id : str, optional
        Scopes the lookup to one customer/account. Leave blank for the
        legacy single-tenant/global scope (CLI usage, single-account
        deployments). In a multi-tenant deployment this MUST be passed —
        otherwise one customer's search permanently blocks the same item
        from ever appearing for any other customer.

    Returns
    -------
    bool
    """
    key = _key(seller_item_id)
    row = _conn().execute(
        "SELECT 1 FROM seen_items WHERE account_id = ? AND seller_item_id = ?",
        (_acct(account_id), key),
    ).fetchone()
    return row is not None


def mark_seen(seller_item_id: str, account_id: str = "", meta: dict = None) -> None:
    """
    Record a Seller Item ID as processed for the given account.

    If the (account_id, seller_item_id) pair is already in the database
    this is a no-op — first_seen is never overwritten.

    Parameters
    ----------
    seller_item_id : str
    account_id : str, optional
        See is_seen() — must match what was passed to is_seen() for the
        same customer, or dedupe silently stops working for them.
    meta : dict, optional
        Accepted keys (all optional):
            sku       : str   — CustomLabel / SKU used in the CSV
            title     : str   — listing title
            our_price : float — the StartPrice written into the CSV
    """
    key   = _key(seller_item_id)
    acct  = _acct(account_id)
    meta  = meta or {}
    sku   = str(meta.get("sku",       "")).strip()
    title = str(meta.get("title",     "")).strip()[:120]
    price = float(meta.get("our_price", 0.0))

    _conn().execute(
        """
        INSERT OR IGNORE INTO seen_items
            (account_id, seller_item_id, first_seen, sku, title, our_price, ebay_item_num)
        VALUES (?, ?, ?, ?, ?, ?, '')
        """,
        (acct, key, _now(), sku, title, price),
    )
    _conn().commit()


def add_ebay_item_num(seller_item_id: str, ebay_item_num: str, account_id: str = "") -> None:
    """
    Store the live eBay Item Number for an already-recorded Seller Item ID.

    Called by merge.py after upload confirmation.  Safe to call even if the
    ID isn't in the database yet (prints a warning, does not crash).

    Parameters
    ----------
    seller_item_id : str
    ebay_item_num  : str
    account_id : str, optional
        Must match the account_id the item was originally marked seen
        under, or the update silently matches zero rows.
    """
    key = _key(seller_item_id)
    cur = _conn().execute(
        "UPDATE seen_items SET ebay_item_num = ? WHERE account_id = ? AND seller_item_id = ?",
        (str(ebay_item_num).strip(), _acct(account_id), key),
    )
    _conn().commit()
    if cur.rowcount == 0:
        print(f"  [DEDUPE] Warning: {key} not in database — can't store eBay item num.")


def seen_count(account_id: str | None = None) -> int:
    """
    Return the number of Seller Item IDs recorded in the database.

    Pass account_id to scope the count to one customer; omit it (default)
    for the total across every account, used for operational stats.
    """
    if account_id is None:
        row = _conn().execute("SELECT COUNT(*) FROM seen_items").fetchone()
    else:
        row = _conn().execute(
            "SELECT COUNT(*) FROM seen_items WHERE account_id = ?", (_acct(account_id),)
        ).fetchone()
    return row[0] if row else 0


def all_seen_ids(account_id: str = "") -> set:
    """
    Return a set of all recorded Seller Item IDs (upper-cased) for one
    account/scope.

    At 1,000 listings/day for a year this is ~365,000 strings (~10 MB in RAM).
    Acceptable for deduplication use.  If you ever need to handle millions of
    rows, replace callers with is_seen() point-lookups instead.
    """
    rows = _conn().execute(
        "SELECT seller_item_id FROM seen_items WHERE account_id = ?", (_acct(account_id),)
    ).fetchall()
    return {row[0] for row in rows}


def get_record(seller_item_id: str, account_id: str = "") -> dict:
    """
    Return the full database record for a Seller Item ID, or {} if not found.

    Returns
    -------
    dict with keys: account_id, seller_item_id, first_seen, sku, title,
                    our_price, ebay_item_num
    """
    key = _key(seller_item_id)
    row = _conn().execute(
        "SELECT * FROM seen_items WHERE account_id = ? AND seller_item_id = ?",
        (_acct(account_id), key),
    ).fetchone()
    return dict(row) if row else {}


def update_stats() -> None:
    """
    Record a run timestamp and current item count in the runs table.

    Call this once at the end of each pipeline run (main.py already does this).
    The runs table lets you audit how many items were processed per session.
    """
    count = seen_count()
    _conn().execute(
        "INSERT INTO runs (run_at, total_processed) VALUES (?, ?)",
        (_now(), count),
    )
    _conn().commit()
    print(f"  [DEDUPE] Stats saved — {count} total items in database.")


def reset(confirm: bool = False) -> None:
    """
    Wipe ALL seen records and all run history.

    A backup copy of the database file is made before wiping.
    Requires confirm=True as a safety guard.

    Parameters
    ----------
    confirm : bool
        Must be True or nothing happens.
    """
    if not confirm:
        print("  [DEDUPE] reset() requires confirm=True. Nothing wiped.")
        return

    # Close the thread-local connection before copying/replacing the file
    con = getattr(_local, "conn", None)
    if con:
        con.close()
        _local.conn = None

    if os.path.exists(DB_FILE):
        import shutil
        backup = DB_FILE.replace(".db", "_backup.db")
        shutil.copy2(DB_FILE, backup)
        print(f"  [DEDUPE] Backed up database to {backup}")
        os.remove(DB_FILE)

    # Re-open and recreate schema
    _init_schema(_conn())
    print("  [DEDUPE] seen_items.db has been reset.")


# ── Compatibility stubs (callers that call load() / save() still work) ────────

def load() -> None:
    """
    Compatibility stub — SQLite opens the connection on first use automatically.
    Calling this is a no-op but will not raise an error.
    """
    _conn()   # ensure connection + schema exist


def save() -> None:
    """
    Compatibility stub — every write in this module commits immediately.
    Calling this is a no-op but will not raise an error.
    """
    pass


# ════════════════════════════════════════════════════════════════════
#  INTERNAL HELPERS
# ════════════════════════════════════════════════════════════════════

def _key(seller_item_id: str) -> str:
    """Normalise a Seller Item ID to upper-case with whitespace stripped."""
    return str(seller_item_id).strip().upper()


def _acct(account_id: str | None) -> str:
    """Normalise an account id the same way across every call site."""
    return str(account_id or "").strip()


def _now() -> str:
    """Return current UTC time as an ISO-8601 string."""
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")