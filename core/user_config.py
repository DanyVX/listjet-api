"""
user_config.py — ListJet User Configuration Loader
====================================================
Loads user-specific settings from a JSON file + environment variables,
so the same codebase works for ANY seller / ANY supplier / ANY product
category — nothing hardcoded.

Resolution order for the config file path:
  1. --config CLI argument (passed through by main.py via load(path))
  2. LISTJET_CONFIG environment variable
  3. ./config.json (current working directory)
  4. ~/.listjet/config.json

Secrets (eBay keys) are NEVER stored in the JSON. They live in
environment variables (or a .env file loaded via python-dotenv):
  EBAY_APP_ID, EBAY_CERT_ID, EBAY_DIRECT_TOKEN (optional)

Any string value in the JSON may reference an env var with ${VAR_NAME}.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

# Optional .env support — harmless if python-dotenv isn't installed
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


# ─────────────────────────────────────────────────────────────────────
#  DEFAULTS — every key a user can override, with safe generic values
# ─────────────────────────────────────────────────────────────────────

DEFAULTS: dict = {
    "store": {
        "name": "My eBay Store",
        "marketplace": "EBAY_US",
        "country": "US",
        "currency": "USD",
        # "US" = general eBay, "eBayMotors" = US parts & accessories site,
        # "UK" = general eBay UK (ebay.co.uk)
        "site_id": "US",
    },

    "supplier": {
        # eBay username of the seller you source from. REQUIRED for search.
        "seller_id": "",
        "notes": "",
    },

    "search": {
        "default_max_items": 50,
        "default_condition": None,          # None = any, or "NEW"/"USED"
        "exclude_title_keywords": [],       # e.g. ["reproduction", "damaged"]
    },

    "pricing": {
        # "multiplier": price = source × multiplier (simple, the default).
        # "formula":    fee-calculator pricing using the fields below.
        "strategy": "multiplier",
        "multiplier": 2.0,           # 2.0 = double the source price

        # formula strategy: price = (source*source_buffer + offset) / divisor
        # divisor = 1 - ad_rate - marketplace_fee - other_deduction - target_profit
        "source_buffer": 1.00,       # multiply supplier price (tax cushion etc.)
        "price_offset": 0.30,        # flat $ added to cost basis
        "ad_rate": 0.00,             # promoted-listing % you plan to spend
        "marketplace_fee": 0.136,    # eBay FVF (13.6% most categories, US rate as of 2026-07)
        "other_deduction": 0.00,     # e.g. cash-advance %, extra overhead
        "target_profit": 0.15,       # desired margin on list price
        "round_to": 0.01,
    },

    "shipping": {
        "type": "Flat",
        "service": "USPSPriority",
        "cost": "0.00",
        "dispatch_days": "3",
    },

    "returns": {
        "accepted": "ReturnsAccepted",
        "within": "Days_30",
        "paid_by": "Seller",
        "refund_option": "MoneyBack",
    },

    "categories": {
        # Map lowercase keyword fragments -> eBay leaf category IDs.
        # Users fill this per their niche. Empty map = fallback only.
        "keyword_map": {},
        # Used when no keyword matches. "" lets eBay suggest on upload.
        "fallback_category": "",
    },

    "description": {
        # HTML listing-description theme: "dark" (default, high contrast),
        # "light", or "slate". Sellers can also override individual colours.
        "theme": "dark",
        # Optional custom overrides — any of {background, text, accent} as
        # hex colours. Empty = use the preset above as-is.
        "colors": {},
    },

    "output": {
        "dir_uploads": "output/uploads",     # eBay bulk-upload CSVs
        "dir_tracking": "output/tracking",   # your own pre-listing tracker
        "tracking_columns": ["#", "SKU", "STATUS", "ITEM TITLE",
                             "Seller Item ID", "eBay Item #"],
        # SKU = <sku_prefix><supplier legacyItemId>. Historically hardcoded
        # to "CPW-" (the original carpartswholesale deployment) — override
        # this if you're migrating an existing store that already has
        # CPW-prefixed SKUs live on eBay.
        "sku_prefix": "LJ-",
    },

    "google_sheets": {
        "enabled": False,
        "sheet_id": "",
        "tab": "",
        "service_account_file": "",   # path OR use GOOGLE_KEY_PATH env
    },
}


# ─────────────────────────────────────────────────────────────────────
#  LOADER
# ─────────────────────────────────────────────────────────────────────

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _expand_env(obj: Any) -> Any:
    """Recursively replace ${VAR} in strings with env values ('' if unset)."""
    if isinstance(obj, str):
        return _ENV_PATTERN.sub(lambda m: os.getenv(m.group(1), ""), obj)
    if isinstance(obj, dict):
        return {k: _expand_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env(v) for v in obj]
    return obj


def _candidate_paths() -> list[Path]:
    paths = []
    env_path = os.getenv("LISTJET_CONFIG")
    if env_path:
        paths.append(Path(env_path).expanduser())
    paths.append(Path.cwd() / "config.json")
    paths.append(Path.home() / ".listjet" / "config.json")
    return paths


def load(explicit_path: str | None = None) -> dict:
    """
    Load and return the merged config dict. Missing file -> pure defaults
    (search will fail later with a clear message if supplier.seller_id
    is empty, which is the correct behaviour for a fresh install).
    """
    chosen: Path | None = None
    if explicit_path:
        chosen = Path(explicit_path).expanduser()
        if not chosen.exists():
            raise FileNotFoundError(f"Config file not found: {chosen}")
    else:
        for p in _candidate_paths():
            if p.exists():
                chosen = p
                break

    user: dict = {}
    if chosen:
        with open(chosen, encoding="utf-8") as f:
            user = json.load(f)

    merged = _deep_merge(DEFAULTS, user)
    merged = _expand_env(merged)
    merged["_config_path"] = str(chosen) if chosen else "(defaults)"
    return merged


def get(cfg: dict, dotted: str, default: Any = None) -> Any:
    """get(cfg, 'pricing.target_profit') convenience accessor."""
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node
