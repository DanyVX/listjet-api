"""
config.py — ListJet Runtime Configuration (v2, generic)
========================================================
Every constant below keeps the SAME NAME as v1 so that search.py,
build.py, pricing.py, auth.py, dedupe.py and diagnose.py continue to
work unmodified. Values now come from:

  1. Environment variables (.env supported)   — secrets
  2. User JSON config (config.json)           — business settings
  3. Safe generic defaults                    — everything else

NO CREDENTIALS ARE EVER STORED IN THIS FILE.

To point at a different config file:
    LISTJET_CONFIG=/path/to/config.json  python main.py ...
    or:  python main.py --config /path/to/config.json ...
"""

import os
import sys
from pathlib import Path

import user_config

# ── Load user config (path may be overridden before import via env) ──
CFG = user_config.load(os.getenv("LISTJET_CONFIG"))


def reload(path: str | None = None) -> None:
    """Reload config from an explicit path (used by main.py --config)."""
    global CFG
    CFG = user_config.load(path)
    _apply()


# ═══════════════════════════════════════════════════════════════════
#  1. EBAY API CREDENTIALS  (environment only — never in JSON/repo)
# ═══════════════════════════════════════════════════════════════════

EBAY_APP_ID       = os.getenv("EBAY_APP_ID", "")
EBAY_CERT_ID      = os.getenv("EBAY_CERT_ID", "")
# Optional manual token. Leave UNSET so auth.py auto-fetches and
# auto-refreshes via OAuth client-credentials — no 2-hour manual chore.
EBAY_DIRECT_TOKEN = os.getenv("EBAY_DIRECT_TOKEN", "")

# ── Multiple keysets (one eBay app = one daily Browse API call quota) ──
# Set EBAY_APP_ID_1/EBAY_CERT_ID_1, EBAY_APP_ID_2/EBAY_CERT_ID_2, ... to
# pool several approved keysets so the daily call budget is N × per-app
# limit instead of just one app's limit. Numbering starts at 1 and reads
# until a gap is hit — any number of keysets works, not just 6.
#
# Falls back to the single unnumbered EBAY_APP_ID/EBAY_CERT_ID above if no
# numbered vars are set, so existing single-keyset deployments keep working
# unmodified.
def _load_keysets() -> list[dict]:
    keysets = []
    i = 1
    while True:
        app_id = os.getenv(f"EBAY_APP_ID_{i}", "")
        cert_id = os.getenv(f"EBAY_CERT_ID_{i}", "")
        if not (app_id and cert_id):
            break
        keysets.append({"app_id": app_id, "cert_id": cert_id})
        i += 1

    if not keysets and EBAY_APP_ID and EBAY_CERT_ID:
        keysets.append({"app_id": EBAY_APP_ID, "cert_id": EBAY_CERT_ID})

    return keysets


EBAY_KEYSETS = _load_keysets()

# Per-keyset daily Browse API call cap. eBay's default tier is 5,000/day
# per app — override with EBAY_DAILY_CALL_LIMIT if your approved limit differs.
EBAY_DAILY_CALL_LIMIT = int(os.getenv("EBAY_DAILY_CALL_LIMIT", "5000"))

# Where keyset call counts are tracked so rotation is coordinated across
# separate `python main.py` subprocesses, not just within one run.
EBAY_USAGE_FILE = os.getenv(
    "EBAY_USAGE_FILE", str(Path(__file__).parent / ".ebay_usage.json")
)

if not EBAY_KEYSETS and not EBAY_DIRECT_TOKEN:
    print(
        "[config] WARNING: eBay credentials missing.\n"
        "         Set EBAY_APP_ID_1/EBAY_CERT_ID_1 (or EBAY_APP_ID/EBAY_CERT_ID) "
        "env vars (see .env.example).",
        file=sys.stderr,
    )


# ═══════════════════════════════════════════════════════════════════
#  2. API ENDPOINTS  (static)
# ═══════════════════════════════════════════════════════════════════

OAUTH_URL         = "https://api.ebay.com/identity/v1/oauth2/token"
BROWSE_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
BROWSE_ITEM_URL   = "https://api.ebay.com/buy/browse/v1/item/{}"
TAXONOMY_URL      = "https://api.ebay.com/commerce/taxonomy/v1/category_tree/100/get_category_subtree"


# ═══════════════════════════════════════════════════════════════════
#  3. DYNAMIC CONSTANTS  (populated from CFG by _apply)
# ═══════════════════════════════════════════════════════════════════

# eBay File Exchange format version, keyed by marketplace. See the note
# where this is used in _apply() below.
_FILE_EXCHANGE_VERSION = {
    "EBAY_US": "1193",
    "EBAY_GB": "1193",
}


def _apply() -> None:
    """Populate module-level constants from CFG. Called at import and
    again by reload() when --config is passed."""
    g = globals()
    get = lambda k, d=None: user_config.get(CFG, k, d)  # noqa: E731

    # Store / marketplace
    g["MARKETPLACE_ID"] = get("store.marketplace", "EBAY_US")
    g["SELLER_COUNTRY"] = get("store.country", "US")
    _site               = get("store.site_id", "US")
    g["SITE_ID"]        = _site
    _currency           = get("store.currency", "USD")
    g["CURRENCY"]       = _currency
    g["STORE_NAME"]     = get("store.name", "My eBay Store")

    # Supplier
    g["SOURCE_SELLER"]  = get("supplier.seller_id", "")

    # Pricing (names preserved from v1)
    g["PRICING_STRATEGY"] = str(get("pricing.strategy", "multiplier")).lower()
    g["PRICE_MULTIPLIER"] = float(get("pricing.multiplier", 2.0))
    g["SALES_TAX_BUFFER"] = float(get("pricing.source_buffer", 1.00))
    g["PRICE_OFFSET"]     = float(get("pricing.price_offset", 0.30))
    g["AD_RATE"]          = float(get("pricing.ad_rate", 0.00))
    g["EBAY_FEE"]         = float(get("pricing.marketplace_fee", 0.1325))
    g["LIBERIS"]          = float(get("pricing.other_deduction", 0.00))
    g["TARGET_PROFIT"]    = float(get("pricing.target_profit", 0.15))

    # Shipping / returns (names preserved)
    g["FIXED_SHIPPING_TYPE"]    = get("shipping.type", "Flat")
    # Default was hardcoded to a US-only carrier (USPSPriority) regardless
    # of marketplace — meaningless for a UK listing, since the seller isn't
    # shipping via USPS. Falls back per-marketplace only when the seller
    # hasn't set shipping.service explicitly, so an explicit override (US
    # or UK) always wins. The UK default (RoyalMail2ndClassStandard) is a
    # real eBay File Exchange enum value, but — same discipline as every
    # other UK assumption tonight — treat it as a starting point to verify
    # against one real UK upload, not a guarantee.
    _shipping_defaults = {"EBAY_GB": "RoyalMail2ndClassStandard"}
    g["FIXED_SHIPPING_SERVICE"] = get(
        "shipping.service", _shipping_defaults.get(get("store.marketplace", "EBAY_US"), "USPSPriority")
    )
    g["FIXED_SHIPPING_COST"]    = str(get("shipping.cost", "0.00"))
    g["FIXED_DISPATCH_DAYS"]    = str(get("shipping.dispatch_days", "3"))
    g["FIXED_RETURNS"]          = get("returns.accepted", "ReturnsAccepted")
    g["FIXED_RETURNS_WITHIN"]   = get("returns.within", "Days_30")
    g["FIXED_RETURNS_PAID_BY"]  = get("returns.paid_by", "Seller")
    g["FIXED_REFUND_OPTION"]    = get("returns.refund_option", "MoneyBack")
    # VAT% — optional column (not required for a listing to be accepted),
    # only relevant to VAT-registered sellers. Confirmed as the correct
    # column name ("VAT%", not "VATPercent") directly from eBay's own
    # fx_category_template_EBAY_GB blank template. Left unset by default —
    # written to the CSV only when the seller has actually configured it,
    # see build.py.
    g["VAT_PERCENT"] = get("pricing.vat_percent", "")

    # eBay File-Exchange Action column — SiteID now config-driven. Version
    # confirmed directly from eBay's own official fx_category_template_EBAY_GB
    # blank template: Version=1193 for EBAY_GB, matching EBAY_US exactly.
    _version = _FILE_EXCHANGE_VERSION.get(g["MARKETPLACE_ID"], "1193")
    g["ACTION_COL"] = (
        f"Action(SiteID={_site}|Country={g['SELLER_COUNTRY']}"
        f"|Currency={_currency}|Version={_version}|CC=UTF-8)"
    )
    g["FALLBACK_CATEGORY"] = get("categories.fallback_category", "")

    # Categories — user-provided, generic
    g["KEYWORD_CATEGORY_MAP"] = dict(get("categories.keyword_map", {}) or {})

    # Listing description theme (dark default) + optional custom colours.
    g["DESCRIPTION_THEME"]  = get("description.theme", "dark")
    g["DESCRIPTION_COLORS"] = dict(get("description.colors", {}) or {})

    # Output locations
    g["DIR_UPLOADS_NAME"]  = get("output.dir_uploads", "output/uploads")
    g["DIR_TRACKING_NAME"] = get("output.dir_tracking", "output/tracking")
    g["SKU_PREFIX"]        = str(get("output.sku_prefix", "LJ-"))
    g["TRACKING_COLS"]     = list(get("output.tracking_columns",
                                      ["#", "SKU", "STATUS", "ITEM TITLE",
                                       "Seller Item ID", "eBay Item #"]))
    # Back-compat alias (build.py v1 references SWYFT_COLS)
    g["SWYFT_COLS"] = g["TRACKING_COLS"]

    # Search behaviour
    g["EXCLUDE_TITLE_KEYWORDS"] = [
        s.lower() for s in (get("search.exclude_title_keywords", []) or [])
    ]

    # Google Sheets (optional)
    g["GOOGLE_SHEET_ID"]      = get("google_sheets.sheet_id", "") \
        if get("google_sheets.enabled", False) else ""
    g["GOOGLE_SHEET_TAB"]     = get("google_sheets.tab", "")
    g["SERVICE_ACCOUNT_FILE"] = (
        get("google_sheets.service_account_file", "")
        or os.getenv("GOOGLE_KEY_PATH", "")
    )


# ═══════════════════════════════════════════════════════════════════
#  4. STATIC CONSTANTS  (identical to v1 — pipeline internals)
# ═══════════════════════════════════════════════════════════════════

NO_CONDITION_CATS = set()
VALID_COND = {"1000", "1500", "2000", "2500", "3000",
              "4000", "5000", "6000", "7000"}

BASE_COLS: list = []   # rebuilt in _finalize_cols() since ACTION_COL is dynamic

INLINE_SHIP_COLS = [
    "ShippingType",
    "ShippingService-1:Option",
    "ShippingService-1:Cost",
    "ShippingService-1:AdditionalCost",
    "ShippingService-1:Priority",
]

INLINE_RET_COLS = [
    "ReturnsAcceptedOption",
    "ReturnsWithinOption",
    "ShippingCostPaidByOption",
    "RefundOption",
]

POLICY_COLS = [
    "ShippingProfileName",
    "ReturnProfileName",
    "PaymentProfileName",
]

LISTED_ITEMS_FILE = "listed_items.csv"
SEEN_ITEMS_FILE   = "seen_items.csv"


def _finalize_cols() -> None:
    global BASE_COLS
    BASE_COLS = [
        ACTION_COL, "CustomLabel", "Category", "Title",
        "Description", "Format", "Duration", "StartPrice", "Quantity",
        "Location", "Country", "PostalCode", "DispatchTimeMax", "PicURL",
    ]


# ── Initialise on import ──
_apply()
_finalize_cols()


# Re-finalize columns whenever reload() is called
_orig_reload = reload
def reload(path: str | None = None) -> None:   # noqa: F811
    _orig_reload(path)
    _finalize_cols()
