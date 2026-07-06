"""
sheets.py — Google Sheets Sync for eBay Lister v6
===================================================
Single responsibility: append or update rows in the Swyft eBay Prices
sheet (C.P.W tab) using the Google Sheets API.

No browser sign-in required. Uses a Service Account JSON key file
that you download once from Google Cloud Console.

Setup (one-time):
  1. Go to console.cloud.google.com
  2. Create a project → Enable "Google Sheets API"
  3. Create a Service Account → Download the JSON key
  4. Save the key as:  service_account.json  (next to this script)
  5. Open your Google Sheet → Share it with the service account email
     (the email is inside service_account.json, looks like:
      something@your-project.iam.gserviceaccount.com)
  6. Set GOOGLE_SHEET_ID in config.py (the long ID from the sheet URL)

Install dependency:
  pip install google-auth google-auth-httplib2 google-api-python-client

Public API
----------
  push_to_sheet(rows)   → dict with keys: appended, updated, skipped, errors
  get_existing_skus()   → set of SKU strings already in the sheet
"""

from __future__ import annotations

import os
import time
from typing import List, Dict

import config

# ── Lazy imports so the rest of v6 works even if google libs not installed ──
_SHEETS_AVAILABLE = False
try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    _SHEETS_AVAILABLE = True
except ImportError:
    pass


# ───────────────────────────────────────────────────────────────────
#  CONSTANTS
# ───────────────────────────────────────────────────────────────────

SERVICE_ACCOUNT_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "service_account.json"
)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Column order must match SWYFT_COLS in config.py exactly:
# ["#", "SKU", "STATUS", "ITEM TITLE", "Seller Item ID", "eBay Item #"]
COL_INDEX = {col: i for i, col in enumerate(config.SWYFT_COLS)}

# Retry settings for Google API rate limits (429 / 503)
MAX_RETRIES   = 5
RETRY_BACKOFF = 2.0   # seconds, doubles each retry


# ───────────────────────────────────────────────────────────────────
#  INTERNAL — BUILD SERVICE
# ───────────────────────────────────────────────────────────────────

_service_cache = None


def _get_service():
    """Return a cached Google Sheets API service object."""
    global _service_cache

    if not _SHEETS_AVAILABLE:
        raise ImportError(
            "Google API libraries not installed.\n"
            "Run:  pip install google-auth google-auth-httplib2 google-api-python-client"
        )

    if not os.path.exists(SERVICE_ACCOUNT_FILE):
        raise FileNotFoundError(
            f"Service account key not found: {SERVICE_ACCOUNT_FILE}\n"
            "Download it from Google Cloud Console and save it as service_account.json"
        )

    if _service_cache is None:
        creds = service_account.Credentials.from_service_account_file(
            SERVICE_ACCOUNT_FILE, scopes=SCOPES
        )
        _service_cache = build("sheets", "v4", credentials=creds, cache_discovery=False)

    return _service_cache


def _sheet_range(tab: str, col_start: str = "A", col_end: str = "F") -> str:
    """Build a Sheets range string like 'C.P.W!A:F'."""
    return f"'{tab}'!{col_start}:{col_end}"


# ───────────────────────────────────────────────────────────────────
#  INTERNAL — RETRY WRAPPER
# ───────────────────────────────────────────────────────────────────

def _api_call_with_retry(fn, *args, **kwargs):
    """
    Call a Google Sheets API function with exponential backoff on 429/503.
    fn should be a callable that makes one API request (e.g. a .execute() call).
    """
    delay = RETRY_BACKOFF
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            status = getattr(e, "status_code", None) or getattr(e, "resp", {}).get("status")
            if status in (429, 503) and attempt < MAX_RETRIES:
                print(f"  [SHEETS] Rate limit hit — retrying in {delay:.0f}s (attempt {attempt}/{MAX_RETRIES})")
                time.sleep(delay)
                delay *= 2
            else:
                raise


# ───────────────────────────────────────────────────────────────────
#  PUBLIC — GET EXISTING SKUs
# ───────────────────────────────────────────────────────────────────

def get_existing_skus() -> set:
    """
    Read the SKU column from the C.P.W tab and return all existing values.
    Used to decide whether a row should be appended or updated.

    Returns
    -------
    set of str — every SKU string already in the sheet (empty set on error)
    """
    if not config.GOOGLE_SHEET_ID:
        return set()

    try:
        service = _get_service()
        tab     = config.GOOGLE_SHEET_TAB
        # Read only the SKU column (column B = index 1)
        range_  = _sheet_range(tab, "B", "B")
        result  = _api_call_with_retry(
            service.spreadsheets().values().get(
                spreadsheetId=config.GOOGLE_SHEET_ID,
                range=range_
            ).execute
        )
        values = result.get("values", [])
        # Skip header row (row 1)
        return {row[0].strip() for row in values[1:] if row and row[0].strip()}

    except Exception as e:
        print(f"  [SHEETS] Could not read existing SKUs: {e}")
        return set()


# ───────────────────────────────────────────────────────────────────
#  PUBLIC — PUSH ROWS TO SHEET
# ───────────────────────────────────────────────────────────────────

def push_to_sheet(rows: List[Dict]) -> dict:
    """
    Append new rows and update existing rows in the C.P.W tab.

    For each row in `rows`:
      - If the SKU already exists in the sheet → update STATUS and eBay Item #
      - If the SKU is new → append the full row

    Parameters
    ----------
    rows : list of dict
        Each dict must have keys matching config.SWYFT_COLS:
        ["#", "SKU", "STATUS", "ITEM TITLE", "Seller Item ID", "eBay Item #"]

    Returns
    -------
    dict with keys:
        appended  int   — rows added to sheet
        updated   int   — rows updated in sheet (STATUS + eBay Item #)
        skipped   int   — rows skipped (no SKU or sheet not configured)
        errors    list  — error messages encountered
    """
    result = {"appended": 0, "updated": 0, "skipped": 0, "errors": []}

    # ── Guard: sheet not configured ──────────────────────────────────
    if not config.GOOGLE_SHEET_ID:
        msg = "[SHEETS] GOOGLE_SHEET_ID not set in config.py — skipping sheet sync."
        print(f"  {msg}")
        result["errors"].append(msg)
        result["skipped"] = len(rows)
        return result

    if not rows:
        result["skipped"] = 0
        return result

    # ── Get existing SKUs and their row numbers ───────────────────────
    try:
        service = _get_service()
    except (ImportError, FileNotFoundError) as e:
        print(f"  [SHEETS] Setup error: {e}")
        result["errors"].append(str(e))
        result["skipped"] = len(rows)
        return result

    tab          = config.GOOGLE_SHEET_TAB
    existing_map = _get_sku_row_map(service, tab)   # {sku: sheet_row_number (1-based)}

    to_append = []
    to_update = []   # list of (sheet_row_number, row_dict)

    for row in rows:
        sku = (row.get("SKU") or "").strip()
        if not sku:
            result["skipped"] += 1
            continue

        if sku in existing_map:
            to_update.append((existing_map[sku], row))
        else:
            to_append.append(row)

    # ── Append new rows ───────────────────────────────────────────────
    if to_append:
        values = [_row_to_list(r) for r in to_append]
        try:
            _api_call_with_retry(
                service.spreadsheets().values().append(
                    spreadsheetId=config.GOOGLE_SHEET_ID,
                    range=_sheet_range(tab),
                    valueInputOption="RAW",
                    insertDataOption="INSERT_ROWS",
                    body={"values": values}
                ).execute
            )
            result["appended"] += len(to_append)
            print(f"  [SHEETS] Appended {len(to_append)} new row(s) to {tab}")
        except Exception as e:
            msg = f"Append failed: {e}"
            print(f"  [SHEETS] {msg}")
            result["errors"].append(msg)

    # ── Update existing rows (STATUS + eBay Item # only) ─────────────
    # Batch all updates into a single batchUpdate call for efficiency
    if to_update:
        data = []
        status_col = _col_letter(COL_INDEX["STATUS"])
        ebay_col   = _col_letter(COL_INDEX["eBay Item #"])

        for sheet_row, row in to_update:
            new_status   = row.get("STATUS", "")
            new_ebay_num = row.get("eBay Item #", "")

            # Update STATUS cell
            data.append({
                "range":  f"'{tab}'!{status_col}{sheet_row}",
                "values": [[new_status]]
            })
            # Update eBay Item # cell
            data.append({
                "range":  f"'{tab}'!{ebay_col}{sheet_row}",
                "values": [[new_ebay_num]]
            })

        try:
            _api_call_with_retry(
                service.spreadsheets().values().batchUpdate(
                    spreadsheetId=config.GOOGLE_SHEET_ID,
                    body={"valueInputOption": "RAW", "data": data}
                ).execute
            )
            result["updated"] += len(to_update)
            print(f"  [SHEETS] Updated {len(to_update)} existing row(s) in {tab}")
        except Exception as e:
            msg = f"Batch update failed: {e}"
            print(f"  [SHEETS] {msg}")
            result["errors"].append(msg)

    return result


# ───────────────────────────────────────────────────────────────────
#  INTERNAL HELPERS
# ───────────────────────────────────────────────────────────────────

def _get_sku_row_map(service, tab: str) -> dict:
    """
    Read all rows from the sheet and return {sku: row_number (1-based)}.
    Row 1 is the header — data starts at row 2.
    """
    try:
        result = _api_call_with_retry(
            service.spreadsheets().values().get(
                spreadsheetId=config.GOOGLE_SHEET_ID,
                range=_sheet_range(tab)
            ).execute
        )
        values = result.get("values", [])
        sku_col = COL_INDEX.get("SKU", 1)
        sku_map = {}
        for i, row in enumerate(values[1:], start=2):   # skip header, rows are 1-based
            if len(row) > sku_col:
                sku = row[sku_col].strip()
                if sku:
                    sku_map[sku] = i
        return sku_map
    except Exception as e:
        print(f"  [SHEETS] Could not read sheet rows: {e}")
        return {}


def _row_to_list(row: dict) -> list:
    """Convert a row dict to an ordered list matching SWYFT_COLS."""
    return [str(row.get(col, "") or "") for col in config.SWYFT_COLS]


def _col_letter(index: int) -> str:
    """
    Convert a zero-based column index to a Sheets column letter.
    0 → A, 1 → B, 5 → F, 26 → AA, etc.
    """
    letters = ""
    index += 1   # make 1-based
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters
