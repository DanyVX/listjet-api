"""
migrate_to_sqlite.py — One-time migration: seen_items.json → seen_items.db
===========================================================================
Run this ONCE after dropping the new dedupe.py into your project folder.

    python migrate_to_sqlite.py

What it does
------------
  1. Reads seen_items.json from the same directory.
  2. Imports every seller_item_id record into seen_items.db.
  3. Imports the run history from the stats block (if present).
  4. Verifies the row count matches.
  5. Renames seen_items.json → seen_items.json.migrated  (keeps it as a backup).

After this script finishes successfully:
  • seen_items.db  — your new permanent registry (used by dedupe.py)
  • seen_items.json.migrated  — the original file, kept as read-only backup

You can delete seen_items.json.migrated once you are satisfied the migration
worked correctly.  The new dedupe.py never touches it.

Safe to re-run
--------------
  If seen_items.db already exists, the script uses INSERT OR IGNORE so
  existing records are not overwritten.  Running it twice is harmless.
"""

import json
import os
import sqlite3
import sys
from datetime import datetime

_HERE     = os.path.dirname(os.path.abspath(__file__))
JSON_FILE = os.path.join(_HERE, "seen_items.json")
DB_FILE   = os.path.join(_HERE, "seen_items.db")


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")


def migrate() -> None:
    print("\n" + "=" * 60)
    print("  migrate_to_sqlite.py — seen_items.json → seen_items.db")
    print("=" * 60 + "\n")

    # ── 1. Check source file ──────────────────────────────────────────
    if not os.path.exists(JSON_FILE):
        print(f"  [INFO] {JSON_FILE} not found.")
        print("  Nothing to migrate — starting with a fresh database.")
        _ensure_schema(_open_db())
        print("  seen_items.db created (empty). Done.\n")
        return

    # ── 2. Load JSON ──────────────────────────────────────────────────
    print(f"  Reading {JSON_FILE} ...")
    with open(JSON_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as exc:
            print(f"\n  [ERROR] seen_items.json is not valid JSON: {exc}")
            print("  Fix or delete the file and re-run.\n")
            sys.exit(1)

    items = data.get("seller_item_ids", {})
    stats = data.get("stats", {})

    print(f"  Found {len(items)} seller item records in JSON.\n")

    # ── 3. Open / create database ─────────────────────────────────────
    con = _open_db()
    _ensure_schema(con)

    # ── 4. Migrate seller_item_ids ────────────────────────────────────
    inserted = 0
    skipped  = 0

    for raw_id, entry in items.items():
        key = str(raw_id).strip().upper()

        first_seen    = str(entry.get("first_seen",    _now())).strip() or _now()
        sku           = str(entry.get("sku",           "")).strip()
        title         = str(entry.get("title",         "")).strip()[:120]
        our_price_raw = entry.get("our_price", 0.0)
        ebay_item_num = str(entry.get("ebay_item_num", "")).strip()

        try:
            our_price = float(our_price_raw)
        except (TypeError, ValueError):
            our_price = 0.0

        cur = con.execute(
            """
            INSERT OR IGNORE INTO seen_items
                (account_id, seller_item_id, first_seen, sku, title, our_price, ebay_item_num)
            VALUES ('', ?, ?, ?, ?, ?, ?)
            """,
            (key, first_seen, sku, title, our_price, ebay_item_num),
        )
        if cur.rowcount:
            inserted += 1
        else:
            skipped += 1

    con.commit()
    print(f"  Inserted : {inserted} records")
    if skipped:
        print(f"  Skipped  : {skipped} (already existed in DB — not overwritten)")

    # ── 5. Migrate stats → runs table ────────────────────────────────
    last_run = stats.get("last_run")
    if last_run:
        total = stats.get("total_processed", len(items))
        con.execute(
            "INSERT INTO runs (run_at, total_processed) VALUES (?, ?)",
            (str(last_run).strip(), int(total)),
        )
        con.commit()
        print(f"  Run history: imported last_run={last_run}, total={total}")

    # ── 6. Verify ─────────────────────────────────────────────────────
    db_count = con.execute("SELECT COUNT(*) FROM seen_items").fetchone()[0]
    print(f"\n  Verification: {db_count} rows in seen_items.db")

    if db_count < len(items):
        print(f"\n  [WARN] DB has fewer rows ({db_count}) than JSON ({len(items)}).")
        print("  This can happen if some JSON keys were duplicates (same ID, different case).")
        print("  Check the output above — if all inserts + skips = JSON count, you're fine.")
    else:
        print("  ✓ Row count matches (or exceeds) JSON record count.")

    # ── 7. Rename original JSON file to .migrated ─────────────────────
    migrated_path = JSON_FILE + ".migrated"
    try:
        os.rename(JSON_FILE, migrated_path)
        print(f"\n  Original JSON renamed to: {migrated_path}")
        print("  (Keep it as a backup. Delete when you're confident the DB is correct.)")
    except OSError as exc:
        print(f"\n  [WARN] Could not rename JSON file: {exc}")
        print("  The database was written successfully. Rename the JSON manually.")

    con.close()

    print("\n" + "=" * 60)
    print("  Migration complete.")
    print(f"  Your registry is now: seen_items.db")
    print("=" * 60 + "\n")


# ════════════════════════════════════════════════════════════════════
#  HELPERS
# ════════════════════════════════════════════════════════════════════

def _open_db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_FILE)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _ensure_schema(con: sqlite3.Connection) -> None:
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


# ════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    migrate()