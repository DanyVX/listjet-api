"""
categories.py — eBay category identification & leaf/parent classification
==========================================================================
Single source of truth for "what eBay category does this product belong
to?" and "is this category a listable leaf or a parent/root node?".

Marketplace-keyed: each marketplace (EBAY_US, EBAY_GB, ...) has its own
bundled taxonomy file and its own cache, since category trees don't line
up across eBay sites (a category id that's a leaf on ebay.com may not
even exist on ebay.co.uk). Every public function takes an optional
`marketplace` argument defaulting to "EBAY_US" so existing single-market
callers keep working unmodified.

It reads the bundled taxonomy file produced by build_taxonomy.py:

    core/data/ebay_categories_us.json   (EBAY_US)
    core/data/ebay_categories_gb.json   (EBAY_GB)

If that file is missing or a given id isn't in it, EBAY_US falls back to
a small hand-verified BOOTSTRAP map so the two things that actually
matter still work correctly out of the box even before a sync has run:

  • is_leaf()/is_parent() — used by the upload-readiness validator so a
    genuine leaf (e.g. Fenders 33644) is never mis-flagged as a
    "parent/root category" (the false positive that blocked exports).
  • resolve_category() — picks the best category for an item, preferring
    the source eBay item's own category (the most reliable signal).

Other marketplaces (currently just EBAY_GB) have no hand-verified
bootstrap — there's no equivalent "must not regress" set of ids to
protect yet, so an unsynced GB marketplace simply returns "unknown" for
everything (is_leaf -> None, is_parent -> False, i.e. never falsely
blocks a listing) until build_taxonomy.py has synced it.

Public API
----------
    is_leaf(cat_id, marketplace="EBAY_US")      -> bool | None
    is_parent(cat_id, marketplace="EBAY_US")     -> bool
    category_name(cat_id, marketplace="EBAY_US") -> str
    resolve_category(..., marketplace="EBAY_US") -> str
    loaded(marketplace="EBAY_US")                -> bool
    synced(marketplace="EBAY_US")                -> bool
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

_DATA_DIR = Path(__file__).parent / "data"

# Marketplace -> bundled taxonomy filename.
_DATA_FILES = {
    "EBAY_US": _DATA_DIR / "ebay_categories_us.json",
    "EBAY_GB": _DATA_DIR / "ebay_categories_gb.json",
}


def _data_file(marketplace: str) -> Path:
    """Taxonomy file path for a marketplace, falling back to the US file
    for any marketplace we don't have a dedicated file mapping for yet."""
    return _DATA_FILES.get(marketplace, _DATA_FILES["EBAY_US"])


# Hand-verified fallback for the ids the codebase/config actually reference
# on EBAY_US, so leaf/parent checks are correct there even before the full
# taxonomy is synced. Deliberately EBAY_US-only — see module docstring.
# leaf=True  → a listable leaf category (eBay accepts a listing here).
# leaf=False → a parent/root node (eBay rejects listings with ErrorCode 107).
_BOOTSTRAP: dict[str, dict] = {
    # Roots / parents that must be rejected.
    "6030":   {"name": "eBay Motors", "leaf": False},
    "131090": {"name": "Parts & Accessories", "leaf": False},
    "33637":  {"name": "Car & Truck Parts", "leaf": False},
    "33561":  {"name": "Exterior Parts & Accessories", "leaf": False},
    "33557":  {"name": "Interior Parts & Accessories", "leaf": False},
    # Real leaves used by the shipped auto-parts config — these were being
    # wrongly blocklisted as "parent" categories.
    "262146": {"name": "Bumpers & Parts", "leaf": True},
    "33640":  {"name": "Valances", "leaf": True},
    "33644":  {"name": "Fenders", "leaf": True},
    "50455":  {"name": "Splash Guards & Mud Flaps", "leaf": True},
}
_BOOTSTRAP_BY_MARKETPLACE: dict[str, dict] = {
    "EBAY_US": _BOOTSTRAP,
}

# Per-marketplace cache: {marketplace: {cat_id: {"name","parent","leaf"}}}
_index: dict[str, dict] = {}
_file_read: dict[str, bool] = {}   # a data file was read (bootstrap or full)
_synced: dict[str, bool] = {}      # the file was produced by build_taxonomy


def _load(marketplace: str = "EBAY_US") -> dict:
    """Load and cache one marketplace's category index (full file merged
    over that marketplace's bootstrap, if any)."""
    if marketplace in _index:
        return _index[marketplace]

    bootstrap = _BOOTSTRAP_BY_MARKETPLACE.get(marketplace, {})
    index: dict = {cid: {"name": v["name"], "parent": "", "leaf": v["leaf"]}
                   for cid, v in bootstrap.items()}
    file_read = False
    synced = False
    try:
        raw = json.loads(_data_file(marketplace).read_text(encoding="utf-8"))
        cats = raw.get("categories") or {}
        if cats:
            # File wins over bootstrap for any overlapping ids.
            for cid, v in cats.items():
                index[str(cid)] = {
                    "name": v.get("name", ""),
                    "parent": str(v.get("parent", "")),
                    "leaf": bool(v.get("leaf", False)),
                }
            file_read = True
            # A non-empty generated_at means build_taxonomy wrote the full
            # tree; the shipped bootstrap leaves it blank.
            synced = bool(str(raw.get("generated_at", "")).strip())
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        # Corrupt/unreadable file — keep bootstrap only.
        pass

    _index[marketplace] = index
    _file_read[marketplace] = file_read
    _synced[marketplace] = synced
    return index


def loaded(marketplace: str = "EBAY_US") -> bool:
    """True once a taxonomy data file (bootstrap or full) has been read
    for this marketplace."""
    _load(marketplace)
    return _file_read.get(marketplace, False)


def synced(marketplace: str = "EBAY_US") -> bool:
    """True only when the FULL eBay tree (build_taxonomy output) is
    present for this marketplace."""
    _load(marketplace)
    return _synced.get(marketplace, False)


def _norm(cat_id) -> str:
    return str(cat_id or "").strip()


def is_leaf(cat_id, marketplace: str = "EBAY_US") -> Optional[bool]:
    """True if a known leaf, False if a known parent, None if unknown to us."""
    cid = _norm(cat_id)
    if not cid:
        return None
    rec = _load(marketplace).get(cid)
    return None if rec is None else bool(rec["leaf"])


def is_parent(cat_id, marketplace: str = "EBAY_US") -> bool:
    """
    True only when we KNOW the id is a non-leaf parent/root node.
    Unknown ids return False so validation never blocks a category we
    simply haven't catalogued yet — eBay's own upload will reject a true
    parent, and we don't want to raise a false alarm on a valid leaf.
    """
    return is_leaf(cat_id, marketplace) is False


def category_name(cat_id, marketplace: str = "EBAY_US") -> str:
    """Human-readable name for a category id, or '' if unknown."""
    rec = _load(marketplace).get(_norm(cat_id))
    return rec["name"] if rec else ""


def _best_leaf_for_title(title: str, marketplace: str = "EBAY_US") -> str:
    """
    Best-effort title→leaf match against the full taxonomy leaf names.
    Only usable when the full tree is synced (bootstrap is too small to
    match arbitrary products). Returns '' when nothing sensible matches.
    """
    if not synced(marketplace) or not title:
        return ""
    words = {w for w in title.lower().replace("/", " ").split() if len(w) > 2}
    if not words:
        return ""
    best_id, best_score = "", 0
    for cid, rec in _load(marketplace).items():
        if not rec["leaf"] or not rec["name"]:
            continue
        name_words = {w for w in rec["name"].lower().split() if len(w) > 2}
        score = len(words & name_words)
        if score > best_score:
            best_id, best_score = cid, score
    # Require at least two overlapping words to avoid spurious single-word hits.
    return best_id if best_score >= 2 else ""


def search(q: str, marketplace: str = "EBAY_US", limit: int = 20) -> list[dict]:
    """
    Ranked leaf-category candidates whose name contains every word in `q`
    (case-insensitive) — powers a type-ahead category picker. Only
    listable leaves are returned (matches is_leaf's contract: a category
    a seller could actually map a keyword to). Empty when the full tree
    isn't synced for this marketplace, same as _best_leaf_for_title.
    """
    words = [w for w in q.lower().split() if w]
    if not words or not synced(marketplace):
        return []
    hits = []
    for cid, rec in _load(marketplace).items():
        if not rec["leaf"] or not rec["name"]:
            continue
        name_lower = rec["name"].lower()
        if all(w in name_lower for w in words):
            hits.append({"id": cid, "name": rec["name"]})
    # Shorter names first — for a query like "phone case", "Phone Cases"
    # is a more useful match than "Cell Phone Accessory Cases & Covers".
    hits.sort(key=lambda h: len(h["name"]))
    return hits[:limit]


def resolve_category(
    *,
    keyword: str = "",
    title: str = "",
    source_category_id: str = "",
    keyword_map: dict | None = None,
    fallback: str = "",
    marketplace: str = "EBAY_US",
) -> str:
    """
    Pick the best eBay category id for an item.

    Priority:
      1. An explicit keyword_map override (user-curated intent).
      2. The source eBay item's own category id — the most reliable signal,
         since eBay already accepted that item under it. Skipped only if we
         KNOW it's a parent/root node.
      3. A title→leaf match against the full taxonomy.
      4. The configured fallback category.

    This ordering fixes the item-number-mode bug where a configured
    fallback used to override the item's real category, mis-categorising
    entire batches.
    """
    keyword_map = keyword_map or {}

    kw = (keyword or "").lower()
    for fragment, cat_id in keyword_map.items():
        # fragment is lowercased too — keyword_map keys are user-typed (via
        # listjet-web's category-mapping UI) and shouldn't need to match
        # kw's case exactly to count as an override.
        frag = str(fragment or "").lower()
        if frag and frag in kw:
            return str(cat_id)

    src = _norm(source_category_id)
    if src and not is_parent(src, marketplace):
        return src

    guessed = _best_leaf_for_title(title, marketplace)
    if guessed:
        return guessed

    return str(fallback or "")
