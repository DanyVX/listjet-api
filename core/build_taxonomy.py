"""
build_taxonomy.py — Generate the bundled eBay category taxonomy file
=====================================================================
Downloads eBay's *complete* category tree for a marketplace (default
EBAY_US) via the Taxonomy API and flattens it into a compact JSON file
that ships with the app, one file per marketplace:

    core/data/ebay_categories_us.json   (EBAY_US)
    core/data/ebay_categories_gb.json   (EBAY_GB)

Those files are what categories.py reads at runtime to (a) identify the
right leaf category for a product and (b) tell a genuine leaf category
apart from a parent/root node — so the upload-readiness validator stops
false-flagging valid leaves (e.g. Fenders 33644) as "parent categories".

Runtime never needs to call the Taxonomy API: the JSON is committed to
the repo. Re-run this script whenever you want to refresh a tree (eBay
changes categories a few times a year):

    cd core && python build_taxonomy.py            # EBAY_US
    cd core && python build_taxonomy.py EBAY_GB
    cd core && python build_taxonomy.py EBAY_MOTORS

Requires the same eBay OAuth credentials as the rest of the pipeline
(EBAY_APP_ID/EBAY_CERT_ID, or the numbered keyset variants) — it reuses
auth.get_token().

Output format
-------------
    {
      "marketplace_id": "EBAY_US",
      "category_tree_id": "0",
      "generated_at": "2026-07-16T12:00:00Z",
      "categories": {
        "6030":  {"name": "eBay Motors", "parent": "", "leaf": false},
        "33644": {"name": "Fenders",     "parent": "33559", "leaf": true},
        ...
      }
    }
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import requests

import auth
import config

# eBay Taxonomy API endpoints (not the item Browse API).
_TAXONOMY_BASE = "https://api.ebay.com/commerce/taxonomy/v1"
_DEFAULT_TREE_URL = _TAXONOMY_BASE + "/get_default_category_tree_id"
_TREE_URL = _TAXONOMY_BASE + "/category_tree/{tree_id}"

DATA_DIR = Path(__file__).parent / "data"
OUTPUT_FILES = {
    "EBAY_US": DATA_DIR / "ebay_categories_us.json",
    "EBAY_GB": DATA_DIR / "ebay_categories_gb.json",
}
OUTPUT_FILE = OUTPUT_FILES["EBAY_US"]  # back-compat default for existing callers


def output_file_for(marketplace_id: str) -> Path:
    """Where a marketplace's synced taxonomy file lives. Falls back to the
    US path for any marketplace without a dedicated file mapping yet."""
    return OUTPUT_FILES.get(marketplace_id, OUTPUT_FILES["EBAY_US"])


def _headers(marketplace_id: str) -> dict:
    return {
        "Authorization": f"Bearer {auth.get_token()}",
        "X-EBAY-C-MARKETPLACE-ID": marketplace_id,
        "Accept": "application/json",
    }


def _get_default_tree_id(session: requests.Session, marketplace_id: str) -> str:
    resp = session.get(
        _DEFAULT_TREE_URL,
        headers=_headers(marketplace_id),
        params={"marketplace_id": marketplace_id},
        timeout=30,
    )
    resp.raise_for_status()
    return str(resp.json()["categoryTreeId"])


def _flatten(node: dict, parent_id: str, out: dict) -> None:
    """Depth-first flatten of eBay's nested category tree nodes."""
    cat = node.get("category") or {}
    cat_id = str(cat.get("categoryId", "")).strip()
    children = node.get("childCategoryTreeNodes") or []
    if cat_id:
        out[cat_id] = {
            "name": cat.get("categoryName", ""),
            "parent": parent_id,
            # eBay marks leaves explicitly; a node with no children is also a leaf.
            "leaf": bool(node.get("leafCategory", not children)),
        }
    for child in children:
        _flatten(child, cat_id or parent_id, out)


def fetch_taxonomy(marketplace_id: str = "EBAY_US") -> dict:
    """Fetch and flatten the full category tree. Returns the output dict."""
    session = requests.Session()
    tree_id = _get_default_tree_id(session, marketplace_id)
    resp = session.get(
        _TREE_URL.format(tree_id=tree_id),
        headers=_headers(marketplace_id),
        timeout=120,
    )
    resp.raise_for_status()
    tree = resp.json()

    categories: dict = {}
    root = tree.get("rootCategoryNode")
    if root:
        # The root node itself is not a listable category; start from its children
        # but keep the root recorded (parent="") so is_parent() knows it.
        _flatten(root, "", categories)

    return {
        "marketplace_id": marketplace_id,
        "category_tree_id": tree_id,
        "generated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "categories": categories,
    }


def main(argv: list[str]) -> int:
    marketplace_id = argv[1] if len(argv) > 1 else "EBAY_US"
    config.reload() if hasattr(config, "reload") else None
    print(f"[taxonomy] Fetching full eBay category tree for {marketplace_id} …")
    try:
        data = fetch_taxonomy(marketplace_id)
    except Exception as exc:  # noqa: BLE001 — CLI: surface any failure clearly
        print(f"[taxonomy] FAILED: {exc}", file=sys.stderr)
        return 1

    out_path = output_file_for(marketplace_id)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    n = len(data["categories"])
    leaves = sum(1 for c in data["categories"].values() if c["leaf"])
    print(f"[taxonomy] Wrote {n} categories ({leaves} leaves) to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
