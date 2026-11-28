"""
main.py — ListJet Pipeline (v2, generic)
=========================================
Generate eBay bulk-upload CSVs from any supplier's eBay inventory.

TWO MODES
---------
1. CLI (non-interactive) — for scripts and the ListJet web backend:

   python main.py --keyword "phone case" --seller some_wholesaler \
                  --max-items 50 --location "Miami,FL" --postal 33101 \
                  --json

2. Interactive — run with no arguments and answer prompts:

   python main.py

Config file (business settings, pricing, shipping) resolves from:
   --config PATH  >  $LISTJET_CONFIG  >  ./config.json  >  ~/.listjet/config.json

Credentials come ONLY from env vars: EBAY_APP_ID, EBAY_CERT_ID.
See .env.example.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor


# ─────────────────────────────────────────────────────────────────────
#  ARGUMENTS  (parsed before config import so --config takes effect)
# ─────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="listjet",
        description="Generate eBay bulk-upload CSVs from any supplier.",
    )
    p.add_argument("--config", help="Path to config.json")
    p.add_argument("--keyword", help="Search keyword (enables non-interactive mode)")
    p.add_argument("--seller", help="Override supplier eBay username for this run")
    p.add_argument("--item-ids", default="",
                   help="Comma-separated eBay item numbers to list directly — "
                        "skips the keyword search and fetches exactly these "
                        "items (enables non-interactive mode)")
    p.add_argument("--account-id", default="",
                   help="Opaque per-customer id used to scope the seen-items "
                        "dedupe registry in multi-tenant deployments")
    p.add_argument("--min-price", type=float, default=None)
    p.add_argument("--max-price", type=float, default=None)
    p.add_argument("--condition", choices=["ANY", "NEW", "USED"], default="ANY")
    p.add_argument("--quantity", type=int, default=1, help="Units per listing")
    p.add_argument("--max-items", type=int, default=50)
    p.add_argument("--location", default=None, help='e.g. "Miami,FL"')
    p.add_argument("--postal", default=None, help="5-digit ZIP")
    p.add_argument("--dispatch", type=int, default=None,
                   help="Handling days (default: config shipping.dispatch_days)")
    p.add_argument("--output-dir", default=None,
                   help="Override output directory for this run")
    p.add_argument("--json", action="store_true",
                   help="Emit machine-readable JSON summary on stdout "
                        "(all progress goes to stderr)")
    p.add_argument("--events", action="store_true",
                   help="Emit @@EVT@@-prefixed JSON progress events on "
                        "stderr as the pipeline runs (for the streaming "
                        "web API). Implies --json semantics for stdout.")
    p.add_argument("--yes", action="store_true",
                   help="Skip confirmation prompt in interactive mode")
    # ── Pricing modes (Automatic is the default; Manual takes explicit
    #    per-item prices from the web UI's single-items queue) ──────────
    p.add_argument("--pricing-mode", choices=["automatic", "manual"], default="automatic")
    p.add_argument("--manual-prices", default="",
                   help='JSON object string mapping item id -> price, e.g. '
                        '\'{"233514110264": 24.99}\'')
    p.add_argument("--bulk-adjust-pct", type=float, default=None,
                   help="Apply a batch-wide %% price change after per-item pricing, "
                        "e.g. 10 for +10%%, -15 for -15%%")
    p.add_argument("--round-99", action="store_true",
                   help="Round every listing price down to the nearest .99")
    p.add_argument("--price-floor", type=float, default=None,
                   help="Clamp every listing price to at least this amount")
    p.add_argument("--price-ceiling", type=float, default=None,
                   help="Clamp every listing price to at most this amount")
    p.add_argument("--allow-duplicates", default="",
                   help="Comma-separated item ids the user explicitly chose to "
                        "keep even though they were already listed before "
                        "(the dedupe registry would otherwise skip them)")
    p.add_argument("--locked-items", default="",
                   help="Comma-separated item ids to exclude from bulk price "
                        "adjustments (their price — manual or automatic — is left as-is)")
    # ── Listing description theme ─────────────────────────────────────
    p.add_argument("--desc-theme", default="",
                   help='HTML description theme: "dark" (default), "light", or "slate"')
    p.add_argument("--desc-colors", default="",
                   help='JSON object of custom description colours, e.g. '
                        '\'{"background":"#0f172a","accent":"#2dd4bf","text":"#f8fafc"}\'')
    return p.parse_args()


ARGS = parse_args()
if ARGS.config:
    os.environ["LISTJET_CONFIG"] = ARGS.config
if ARGS.output_dir:
    os.environ["LISTJET_OUTPUT_DIR"] = ARGS.output_dir

# Import AFTER env is set so config picks up the right file
import config            # noqa: E402
import search            # noqa: E402
import dedupe            # noqa: E402
import build             # noqa: E402
import diagnose          # noqa: E402
import validate          # noqa: E402
import categories        # noqa: E402
from auth import EbayQuotaExhaustedError, EbayAuthError  # noqa: E402

JSON_MODE = ARGS.json or ARGS.events
EVENTS_MODE = ARGS.events

# Set to True the moment valid JSON has been printed to stdout. The
# top-level safety net at the bottom of this file checks it before the
# process exits — if something manages to terminate the pipeline without
# going through one of the normal "print JSON, then sys.exit()" paths
# (an unexpected SystemExit, an exception type that slips past `except
# Exception`, etc.), the web API would otherwise see a process that exited
# with nothing parseable on stdout and can only show a generic error.
_JSON_EMITTED = False


def log(msg: str = "") -> None:
    """In --json mode, human output goes to stderr; stdout stays clean JSON."""
    print(msg, file=sys.stderr if JSON_MODE else sys.stdout)


def emit(event_type: str, **fields) -> None:
    """
    Emit one structured progress event on stderr, prefixed so the streaming
    web API (server.py) can pick it out of the human-readable log lines
    around it. No-op unless --events was passed — the CLI and non-streaming
    --json path never pay for this.
    """
    if not EVENTS_MODE:
        return
    payload = {"type": event_type, **fields}
    print("@@EVT@@" + json.dumps(payload), file=sys.stderr, flush=True)


def print_json(payload: dict) -> None:
    """Print the final JSON result to stdout and record that it happened —
    see _JSON_EMITTED above."""
    global _JSON_EMITTED
    print(json.dumps(payload))
    _JSON_EMITTED = True


# ─────────────────────────────────────────────────────────────────────
#  SETTINGS — non-interactive (CLI) path
# ─────────────────────────────────────────────────────────────────────

def settings_from_args() -> dict:
    errors = []

    # Direct item-number mode: the user supplies exact eBay item numbers,
    # so no keyword and no supplier username are needed — the Browse API
    # item endpoint takes just the id.
    item_ids = []
    seen_ids = set()
    for raw_id in (ARGS.item_ids or "").replace("\n", ",").split(","):
        iid = raw_id.strip()
        if not iid or iid in seen_ids:
            continue
        seen_ids.add(iid)
        if not re.fullmatch(r"\d{9,19}", iid):
            errors.append(f"'{iid}' is not a valid eBay item number (expect 9-19 digits)")
            continue
        item_ids.append(iid)

    # If the user attempted item mode at all, don't pile on keyword/seller
    # errors when their ids happened to be invalid — the id errors above
    # already tell them exactly what to fix.
    item_mode_attempted = bool((ARGS.item_ids or "").strip())
    if not ARGS.keyword and not item_ids and not item_mode_attempted:
        errors.append("--keyword or --item-ids is required in non-interactive mode")
    seller = ARGS.seller or config.SOURCE_SELLER
    if not seller and not item_ids and not item_mode_attempted:
        errors.append("supplier missing: pass --seller or set supplier.seller_id in config.json")
    location = ARGS.location or ""
    postal = ARGS.postal or ""
    # US ("City,ST" + 5-digit ZIP) vs. UK (free-text location + postcode) —
    # driven by the loaded config's store.country, already resolved by the
    # time this runs (config.reload() happens during argument parsing).
    if getattr(config, "SELLER_COUNTRY", "US") == "US":
        if not re.fullmatch(r"[^,]+,\s*[A-Za-z]{2}", location or ""):
            errors.append('--location must be "City,ST" (e.g. "Miami,FL")')
        if not re.fullmatch(r"\d{5}", postal or ""):
            errors.append("--postal must be a 5-digit ZIP")
    else:
        if not location.strip():
            errors.append("--location is required")
        if not re.fullmatch(r"[A-Za-z]{1,2}\d[A-Za-z\d]?\s*\d[A-Za-z]{2}", postal or "", re.IGNORECASE):
            errors.append("--postal must be a valid UK postcode (e.g. SW1A 1AA)")

    if errors:
        if JSON_MODE:
            print_json({"status": "error", "errors": errors})
        else:
            for e in errors:
                log(f"  ERROR: {e}")
        sys.exit(2)

    if ARGS.seller:
        # Per-run supplier override
        config.SOURCE_SELLER = ARGS.seller

    min_p, max_p = ARGS.min_price, ARGS.max_price
    if min_p and max_p and min_p > max_p:
        min_p, max_p = max_p, min_p

    manual_prices = {}
    if (ARGS.manual_prices or "").strip():
        try:
            parsed = json.loads(ARGS.manual_prices)
            if isinstance(parsed, dict):
                manual_prices = {str(k): v for k, v in parsed.items()}
        except (TypeError, ValueError):
            errors.append("--manual-prices must be a JSON object string, e.g. '{\"12345\": 19.99}'")

    if errors:
        if JSON_MODE:
            print_json({"status": "error", "errors": errors})
        else:
            for e in errors:
                log(f"  ERROR: {e}")
        sys.exit(2)

    locked_items = [x.strip() for x in (ARGS.locked_items or "").split(",") if x.strip()]

    desc_colors = {}
    if (ARGS.desc_colors or "").strip():
        try:
            parsed = json.loads(ARGS.desc_colors)
            if isinstance(parsed, dict):
                desc_colors = {str(k): str(v) for k, v in parsed.items()}
        except (ValueError, TypeError):
            desc_colors = {}

    return {
        "keyword":         (ARGS.keyword or "").strip(),
        "item_ids":        item_ids,
        "min_price":       min_p,
        "max_price":       max_p,
        "condition":       None if ARGS.condition == "ANY" else ARGS.condition,
        "quantity":        max(1, ARGS.quantity),
        "max_items":       max(1, ARGS.max_items),
        "location":        location.strip(),
        "postal":          postal.strip(),
        "dispatch":        ARGS.dispatch if ARGS.dispatch is not None
                           else int(config.FIXED_DISPATCH_DAYS),
        "account_id":      (ARGS.account_id or "").strip(),
        "pricing_mode":    ARGS.pricing_mode,
        "manual_prices":   manual_prices,
        "bulk_adjust_pct": ARGS.bulk_adjust_pct,
        "round_99":        bool(ARGS.round_99),
        "min_price_floor": ARGS.price_floor,
        "max_price_ceiling": ARGS.price_ceiling,
        "locked_items":    locked_items,
        "allow_duplicates": {x.strip().upper() for x in
                             (ARGS.allow_duplicates or "").split(",") if x.strip()},
        "description_theme":  (ARGS.desc_theme or "").strip(),
        "description_colors": desc_colors,
    }


# ─────────────────────────────────────────────────────────────────────
#  SETTINGS — interactive path (v1 behaviour, genericized text)
# ─────────────────────────────────────────────────────────────────────

def _ask_float(prompt: str):
    while True:
        r = input(prompt).strip()
        if not r:
            return None
        try:
            return max(0.0, float(r))
        except ValueError:
            print("  Enter a number e.g. 9.99")


def _ask_int(prompt: str, default: int, lo: int = 0, hi: int = 9999) -> int:
    while True:
        r = input(f"  {prompt} [{default}]: ").strip()
        if not r:
            return default
        try:
            v = int(r)
            if lo <= v <= hi:
                return v
            print(f"  Enter a number between {lo} and {hi}.")
        except ValueError:
            print("  Enter a whole number.")


def settings_interactive() -> dict:
    print("\n" + "=" * 62)
    print(f"   ListJet — {config.STORE_NAME}")
    print("=" * 62)

    seller = config.SOURCE_SELLER
    if not seller:
        seller = input("  Supplier eBay username: ").strip()
        if not seller:
            print("  No supplier set. Exiting.")
            sys.exit(0)
        config.SOURCE_SELLER = seller
    else:
        print(f"  Supplier : {seller}   (from {config.CFG.get('_config_path')})")

    print(f"""
  Shipping : {config.FIXED_SHIPPING_TYPE} / {config.FIXED_SHIPPING_SERVICE} / ${config.FIXED_SHIPPING_COST}
  Returns  : {config.FIXED_RETURNS_WITHIN.replace('_', ' ')}, {config.FIXED_RETURNS_PAID_BY} pays, {config.FIXED_REFUND_OPTION}
  (edit config.json to change these)
""")

    print("-- KEYWORD -------------------------------------------------")
    keyword = input("  Search keyword: ").strip()
    if not keyword:
        print("  No keyword entered. Exiting.")
        sys.exit(0)

    print("\n-- PRICE FILTER --------------------------------------------")
    min_price = _ask_float("  Min price  (Enter = no limit): $")
    max_price = _ask_float("  Max price  (Enter = no limit): $")
    if min_price and max_price and min_price > max_price:
        min_price, max_price = max_price, min_price

    print("\n-- CONDITION -----------------------------------------------")
    print("  1. Any   2. New only   3. Used only")
    condition = {"2": "NEW", "3": "USED"}.get(
        input("  Choose (1/2/3, default 1): ").strip(), None
    )

    print("\n-- QUANTITY ------------------------------------------------")
    quantity  = _ask_int("Units per listing",    default=1,  lo=1, hi=999)
    max_items = _ask_int("Max listings to find", default=50, lo=1, hi=5000)

    print("\n-- LOCATION ------------------------------------------------")
    while True:
        location = input("  Item location (City,ST): ").strip()
        parts = location.split(",")
        if len(parts) == 2 and len(parts[1].strip()) == 2:
            break
        print("  Use format City,ST with a 2-letter state code.")
    while True:
        postal = input("  ZIP code (5 digits): ").strip()
        if re.fullmatch(r"\d{5}", postal):
            break
        print("  Enter a 5-digit ZIP code.")

    print("\n-- HANDLING TIME -------------------------------------------")
    dispatch = _ask_int("Days to dispatch after payment",
                        default=int(config.FIXED_DISPATCH_DAYS), lo=0, hi=30)

    settings = {
        "keyword": keyword, "min_price": min_price, "max_price": max_price,
        "condition": condition, "quantity": quantity, "max_items": max_items,
        "location": location, "postal": postal, "dispatch": dispatch,
        "account_id": (ARGS.account_id or "").strip(),
        "marketplace": getattr(config, "MARKETPLACE_ID", "EBAY_US"),
    }

    mn = f"${min_price:.2f}" if min_price else "Any"
    mx = f"${max_price:.2f}" if max_price else "Any"
    print("\n" + "=" * 62)
    print(f"  Supplier  : {config.SOURCE_SELLER}")
    print(f"  Keyword   : {keyword}")
    print(f"  Price     : {mn} to {mx}   Condition: {condition or 'Any'}")
    print(f"  Quantity  : {quantity}   Max listings: {max_items}")
    print(f"  Location  : {location}   ZIP: {postal}")
    print("=" * 62)

    if not ARGS.yes and input("\n  Start? (y/n, default y): ").strip().lower() == "n":
        print("  Cancelled.")
        sys.exit(0)
    return settings


# ─────────────────────────────────────────────────────────────────────
#  PIPELINE  (unchanged logic from v1 — proven code)
# ─────────────────────────────────────────────────────────────────────

def _duplicate_entry(item_id: str, title: str, record: dict) -> dict:
    """
    Build a rich duplicate descriptor for the UI so the seller is told
    *when* and *how* an item was listed before — not just that it's a
    repeat. record is the dedupe.get_record() row (may be empty).
    """
    return {
        "item_id": item_id,
        "match_state": (record or {}).get("state") or "legacy_processed",
        "matched_at": (record or {}).get("updated_at") or (record or {}).get("first_seen", ""),
        "match_reason": "Previously processed in ListJet",
        "title": (title or "")[:120],
        # ISO date the item was first listed (from the dedupe registry).
        "first_seen": (record or {}).get("first_seen", ""),
        # The StartPrice we listed it at last time.
        "our_price": (record or {}).get("our_price", 0.0) or 0.0,
        # The live eBay item number from the prior upload, if merge.py
        # recorded it (blank until then).
        "ebay_item_num": (record or {}).get("ebay_item_num", ""),
    }


def search_and_filter(settings: dict) -> list:
    emit("stage", stage="searching", status="start",
         label=f"Searching {config.SOURCE_SELLER or 'supplier'} for “{settings.get('keyword','')}”")
    summaries = search.search_items(settings)
    if not summaries:
        emit("stage", stage="searching", status="done", found=0)
        return []
    dedupe.load()
    account_id = settings.get("account_id") or ""
    allow_dups = settings.get("allow_duplicates") or set()
    new_summaries, skipped = [], 0
    duplicates: list[dict] = []
    excl = getattr(config, "EXCLUDE_TITLE_KEYWORDS", [])
    for summary in summaries:
        seller_id = str(summary.get("legacyItemId") or summary.get("itemId") or "").strip()
        title_l   = (summary.get("title") or "").lower()
        if excl and any(x in title_l for x in excl):
            skipped += 1
            continue
        if dedupe.is_seen(seller_id, account_id=account_id) and seller_id.upper() not in allow_dups:
            skipped += 1
            # Surface who got skipped AND when/how it was listed before, so
            # the UI can tell the seller "listed on <date> at $X — eBay #Y"
            # instead of just flagging it as a duplicate.
            if len(duplicates) < 100:
                record = dedupe.get_record(seller_id, account_id=account_id)
                duplicates.append(_duplicate_entry(
                    seller_id, summary.get("title") or record.get("title", ""), record))
            continue
        new_summaries.append(summary)
    if skipped:
        log(f"[main] {skipped} item(s) skipped (seen or excluded).")
    log(f"[main] {len(new_summaries)} new item(s) to process.\n")
    emit("stage", stage="searching", status="done", found=len(new_summaries), skipped=skipped)
    settings["_duplicates_skipped"] = duplicates
    return new_summaries


def items_from_ids(settings: dict) -> list:
    """
    Direct-listing mode: turn the user's pasted eBay item numbers into the
    same summary dicts the keyword search produces, minus anything already
    listed. fetch_and_build() then fetches full details per id exactly as
    it does for search results — no separate code path downstream.
    """
    emit("stage", stage="searching", status="start", label="Checking your item numbers")
    dedupe.load()
    account_id = settings.get("account_id") or ""
    allow_dups = settings.get("allow_duplicates") or set()
    fresh, already_listed = [], 0
    duplicates: list[dict] = []
    for iid in settings["item_ids"][: max(1, settings.get("max_items", 50))]:
        if dedupe.is_seen(iid, account_id=account_id) and iid.upper() not in allow_dups:
            already_listed += 1
            record = dedupe.get_record(iid, account_id=account_id)
            if len(duplicates) < 100:
                duplicates.append(_duplicate_entry(iid, record.get("title", ""), record))
            continue
        fresh.append({"legacyItemId": iid})
    if already_listed:
        log(f"[main] {already_listed} item number(s) skipped — previously processed.")
    log(f"[main] {len(fresh)} item number(s) to process.\n")
    emit("stage", stage="searching", status="done", found=len(fresh), skipped=already_listed)
    settings["_duplicates_skipped"] = duplicates
    return fresh


FETCH_CONCURRENCY = int(os.environ.get("LISTJET_FETCH_CONCURRENCY", "8"))


def fetch_and_build(summaries: list, settings: dict) -> tuple[list, dict]:
    log(f"[main] Fetching details for {len(summaries)} item(s)...")
    emit("stage", stage="generating", status="start", total=len(summaries))
    account_id = settings.get("account_id") or ""
    rows, skipped, low_confidence = [], 0, 0

    seller_ids = [
        str(s.get("legacyItemId") or s.get("itemId") or "").strip() for s in summaries
    ]
    # This used to fetch one item from eBay at a time in this loop — each a
    # real network round trip — with a fixed 0.3s sleep after every item on
    # top of that. Fine for a handful of items, but it makes total run time
    # scale directly with item count: N sequential network calls always
    # take O(N) wall-clock time, and a batch of hundreds could never fit
    # inside the ~3-minute budget any single web request has (this
    # service's own timeout, and Vercel's maxDuration on top of it) no
    # matter how those timeout numbers get tuned.
    #
    # Fetching concurrently is the actual fix for that ceiling, not another
    # timeout adjustment. Bounded (not unbounded) so a large batch doesn't
    # hammer eBay's API or this instance's own connection pool — and
    # executor.map() returns results in submission order, so everything
    # downstream (dedupe marking, row building, progress events) stays
    # exactly as sequential/single-threaded as it was before; only the
    # actual time spent waiting on eBay happens in parallel now.
    workers = min(FETCH_CONCURRENCY, max(1, len(seller_ids)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        details = list(pool.map(search.fetch_detail, seller_ids))

    for idx, (summary, seller_id, detail) in enumerate(zip(summaries, seller_ids, details), 1):
        title_preview = (summary.get("title") or "")[:42]
        emit("item", index=idx, total=len(summaries), item_id=seller_id,
             title=title_preview, status="fetching")
        if not detail or not detail.get("categoryId"):
            log(f"  {idx:<4} {title_preview:<44} [SKIP] no detail/categoryId")
            skipped += 1
            emit("item", index=idx, total=len(summaries), item_id=seller_id,
                 title=title_preview, status="skipped", reason="no detail returned by eBay")
            continue

        verdict = build.assess_confidence(summary, detail, settings)
        if not verdict["ok"]:
            log(f"  {idx:<4} {title_preview:<44} [SKIP] low confidence: {'; '.join(verdict['reasons'])}")
            low_confidence += 1
            # Still mark it seen — re-fetching the same bad listing on every
            # future run wastes API quota for a result we already rejected.
            dedupe.mark_seen(seller_id, account_id=account_id, meta={"title": title_preview}, state="rejected")
            emit("item", index=idx, total=len(summaries), item_id=seller_id,
                 title=title_preview, status="skipped", reason="; ".join(verdict["reasons"]))
            continue

        row = build.build_row(summary, detail, settings)
        rows.append(row)
        log(f"  {idx:<4} {title_preview:<44} "
            f"${row.get('_source_price', 0):>8.2f} -> ${row.get('_listing_price', 0):>8.2f}")
        dedupe.mark_seen(seller_id, account_id=account_id, meta={
            "sku": row.get("CustomLabel", ""),
            "title": row.get("_title", ""),
            "our_price": row.get("_listing_price", 0.0),
        })
        emit("item", index=idx, total=len(summaries), item_id=seller_id,
             title=row.get("_title", title_preview), status="built",
             price=row.get("_listing_price", 0.0), sku=row.get("CustomLabel", ""))
    if skipped:
        log(f"  [INFO] {skipped} item(s) skipped (no detail).")
    if low_confidence:
        log(f"  [INFO] {low_confidence} item(s) skipped (low confidence — no listing generated).")
    log(f"  {len(rows)} row(s) built.\n")
    emit("stage", stage="generating", status="done", built=len(rows),
         skipped_no_detail=skipped, skipped_low_confidence=low_confidence)
    return rows, {"skipped_no_detail": skipped, "skipped_low_confidence": low_confidence}


def main() -> None:
    non_interactive = bool(ARGS.keyword or ARGS.item_ids)
    try:
        emit("stage", stage="preparing", status="start")
        settings = settings_from_args() if non_interactive else settings_interactive()
        emit("stage", stage="preparing", status="done")

        item_mode = bool(settings.get("item_ids"))
        new_summaries = items_from_ids(settings) if item_mode else search_and_filter(settings)
        if not new_summaries:
            dedupe.update_stats()
            if item_mode:
                message = ("Every item number you provided has already been "
                           "processed previously — nothing new to generate.")
            else:
                message = "No new items found (all seen or no results)."
            if JSON_MODE:
                print_json({"status": "empty", "message": message,
                            "duplicates": settings.get("_duplicates_skipped", [])})
                emit("complete", status="empty")
            else:
                log(f"\n[main] {message}\n")
            sys.exit(0)

        rows, build_stats = fetch_and_build(new_summaries, settings)
        if not rows:
            dedupe.update_stats()
            if item_mode and build_stats["skipped_no_detail"]:
                message = (
                    f"{build_stats['skipped_no_detail']} of the item number(s) couldn't be "
                    "fetched — check they're correct and the listings are still active on eBay."
                    + (f" {build_stats['skipped_low_confidence']} more lacked enough usable "
                       "data (price/photos) to list." if build_stats["skipped_low_confidence"] else "")
                )
            elif build_stats["skipped_low_confidence"] and not build_stats["skipped_no_detail"]:
                message = (
                    f"Found {build_stats['skipped_low_confidence']} matching item(s), but none were "
                    "confident matches (missing price, missing photos, or a weak keyword match) — "
                    "no listings were generated rather than risk a bad one."
                )
            elif build_stats["skipped_low_confidence"] or build_stats["skipped_no_detail"]:
                message = (
                    f"Found {len(new_summaries)} item(s), but none had enough usable data to list "
                    f"({build_stats['skipped_no_detail']} unavailable, "
                    f"{build_stats['skipped_low_confidence']} low-confidence)."
                )
            else:
                message = "No rows built."
            if JSON_MODE:
                print_json({"status": "empty", "message": message})
                emit("complete", status="empty")
            else:
                log(f"\n[main] {message}\n")
            sys.exit(0)

        # ── Bulk pricing pass — applies on top of automatic/manual prices ──
        emit("stage", stage="pricing", status="start")
        pricing_summary = build.apply_bulk_pricing(rows, settings)
        emit("stage", stage="pricing", status="done", **pricing_summary)

        # ── Validation — runs before the CSV is finalised so the score in
        #    the JSON result reflects exactly what gets written to disk ──
        emit("stage", stage="validating", status="start")
        validation = validate.run(rows, settings)
        emit("stage", stage="validating", status="done",
             score=validation["score"], critical=validation["critical_count"],
             warnings=validation["warning_count"])

        emit("stage", stage="finalizing", status="start")
        ebay_path, tracking_path = build.save_both(rows, settings)
        if ebay_path:
            log(f"\n[main] Running diagnostic on {ebay_path}...")
            # In JSON mode, capture diagnostics quietly
            diagnose.diagnose_csv(ebay_path)
        dedupe.update_stats()
        emit("stage", stage="finalizing", status="done")

        if JSON_MODE:
            print_json({
                "status": "success",
                "rows": len(rows),
                "ebay_csv": ebay_path,
                "tracking_csv": tracking_path,
                "total_value": round(sum(r.get("_listing_price", 0) for r in rows), 2),
                "keyword": settings["keyword"] or "direct item numbers",
                "supplier": config.SOURCE_SELLER or "multiple sellers",
                "validation": validation,
                "pricing_summary": pricing_summary,
                "duplicates": settings.get("_duplicates_skipped", []),
                "listings": [
                    {
                        "row": i + 1,
                        "item_id": r.get("_seller_item_id", ""),
                        "sku": r.get("CustomLabel", ""),
                        "title": r.get("_title", r.get("Title", "")),
                        "price": r.get("_listing_price", 0.0),
                        "price_source": r.get("_price_source", "automatic"),
                        "source_price": r.get("_source_price", 0.0),
                        "category": r.get("Category", ""),
                        "category_name": categories.category_name(
                            r.get("Category", ""), getattr(config, "MARKETPLACE_ID", "EBAY_US")
                        ),
                        "description_html": r.get("Description", ""),
                        "image": (r.get("PicURL", "").split("|") or [""])[0],
                    }
                    for i, r in enumerate(rows)
                ],
            })
            emit("complete", status="success")
        else:
            log(f"""
{'='*62}
  {len(rows)} listing(s) ready.
{'='*62}
  eBay upload CSV -> {ebay_path}
  Tracking CSV    -> {tracking_path}

  UPLOAD: ebay.com/sh/reports/uploads  ->  upload the eBay CSV
  SYNC  : python merge.py <ebay_result.csv> {tracking_path}
{'='*62}
""")

    except KeyboardInterrupt:
        log("\n\n  Interrupted.\n")
        sys.exit(130)
    except EbayQuotaExhaustedError as exc:
        if JSON_MODE:
            print_json({"status": "quota_exhausted", "errors": [str(exc)]})
            emit("complete", status="quota_exhausted")
            sys.exit(1)
        raise
    except EbayAuthError as exc:
        # Backend/credentials problem, not a user input problem — server.py
        # maps this to a 503 instead of a 422 so the web app tells the user
        # "try again shortly" rather than "fix your search".
        if JSON_MODE:
            print_json({"status": "auth_error", "errors": [str(exc)]})
            emit("complete", status="auth_error")
            sys.exit(1)
        raise
    except Exception as exc:  # surfaced legibly for the web backend
        if JSON_MODE:
            # Full traceback to stderr — never to the client (server.py
            # keeps stdout/stderr server-side and shows a generic message),
            # but this is what makes an unexpected bug diagnosable from
            # Render's logs instead of a dead end.
            import traceback
            traceback.print_exc(file=sys.stderr)
            print_json({"status": "error", "errors": [str(exc) or type(exc).__name__]})
            emit("complete", status="error")
            sys.exit(1)
        raise


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        # main() already prints valid JSON before every sys.exit() call it
        # makes — this just lets those exits proceed normally.
        raise
    except BaseException as exc:  # noqa: BLE001 — last-resort safety net
        # Anything that reaches here escaped main()'s own exception
        # handling entirely (an exception type that isn't a subclass of
        # Exception, or a bug in the handling itself). Without this, the
        # process would exit with nothing parseable on stdout and the web
        # API could only ever show "something went wrong" with no way to
        # diagnose it. Guarantee *some* valid JSON reaches stdout instead.
        import traceback
        traceback.print_exc(file=sys.stderr)
        if JSON_MODE and not _JSON_EMITTED:
            print_json({"status": "error", "errors": [f"{type(exc).__name__}: {exc}"]})
        sys.exit(1)
