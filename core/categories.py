"""
categories.py — eBay category identification & leaf/parent classification
==========================================================================
Single source of truth for "what eBay category does this product belong
to?" and "is this category a listable leaf or a parent/root node?".

It reads the bundled taxonomy file produced by build_taxonomy.py:

    core/data/ebay_categories_us.json

If that file is missing or a given id isn't in it, the module falls back
to a small hand-verified BOOTSTRAP map so the two things that actually
matter still work correctly out of the box:

  • is_leaf()/is_parent() — used by the upload-readiness validator so a
    genuine leaf (e.g. Fenders 33644) is never mis-flagged as a
    "parent/root category" (the false positive that blocked exports).
  • resolve_category() — picks the best category for an item, preferring
    the source eBay item's own category (the most reliable signal).

Public API
----------
    is_leaf(cat_id)      -> bool | None    # None = unknown to us
    is_parent(cat_id)    -> bool           # True only if a KNOWN non-leaf
    category_name(cat_id) -> str
    resolve_category(...) -> str
    loaded()             -> bool           # True if the full file is present
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

_DATA_FILE = Path(__file__).parent / "data" / "ebay_categories_us.json"

# Hand-verified fallback for the ids the codebase/config actually reference,
# so leaf/parent checks are correct even before the full taxonomy is synced.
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

_index: Optional[dict] = None   # cached {cat_id: {"name","parent","leaf"}}
_file_read = False              # a data file was read (bootstrap or full)
_synced = False                 # the file was produced by build_taxonomy


def _load() -> dict:
    """Load and cache the category index (full file merged over bootstrap)."""
    global _index, _file_read, _synced
    if _index is not None:
        return _index

    index: dict = {cid: {"name": v["name"], "parent": "", "leaf": v["leaf"]}
                   for cid, v in _BOOTSTRAP.items()}
    try:
        raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
        cats = raw.get("categories") or {}
        if cats:
            # File wins over bootstrap for any overlapping ids.
            for cid, v in cats.items():
                index[str(cid)] = {
                    "name": v.get("name", ""),
                    "parent": str(v.get("parent", "")),
                    "leaf": bool(v.get("leaf", False)),
                }
            _file_read = True
            # A non-empty generated_at means build_taxonomy wrote the full
            # tree; the shipped bootstrap leaves it blank.
            _synced = bool(str(raw.get("generated_at", "")).strip())
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        # Corrupt/unreadable file — keep bootstrap only.
        pass

    _index = index
    return _index


def loaded() -> bool:
    """True once a taxonomy data file (bootstrap or full) has been read."""
    _load()
    return _file_read


def synced() -> bool:
    """True only when the FULL eBay tree (build_taxonomy output) is present."""
    _load()
    return _synced


def _norm(cat_id) -> str:
    return str(cat_id or "").strip()


def is_leaf(cat_id) -> Optional[bool]:
    """True if a known leaf, False if a known parent, None if unknown to us."""
    cid = _norm(cat_id)
    if not cid:
        return None
    rec = _load().get(cid)
    return None if rec is None else bool(rec["leaf"])


def is_parent(cat_id) -> bool:
    """
    True only when we KNOW the id is a non-leaf parent/root node.
    Unknown ids return False so validation never blocks a category we
    simply haven't catalogued yet — eBay's own upload will reject a true
    parent, and we don't want to raise a false alarm on a valid leaf.
    """
    return is_leaf(cat_id) is False


def category_name(cat_id) -> str:
    """Human-readable name for a category id, or '' if unknown."""
    rec = _load().get(_norm(cat_id))
    return rec["name"] if rec else ""


def _best_leaf_for_title(title: str) -> str:
    """
    Best-effort title→leaf match against the full taxonomy leaf names.
    Only usable when the full tree is synced (bootstrap is too small to
    match arbitrary products). Returns '' when nothing sensible matches.
    """
    if not synced() or not title:
        return ""
    words = {w for w in title.lower().replace("/", " ").split() if len(w) > 2}
    if not words:
        return ""
    best_id, best_score = "", 0
    for cid, rec in _load().items():
        if not rec["leaf"] or not rec["name"]:
            continue
        name_words = {w for w in rec["name"].lower().split() if len(w) > 2}
        score = len(words & name_words)
        if score > best_score:
            best_id, best_score = cid, score
    # Require at least two overlapping words to avoid spurious single-word hits.
    return best_id if best_score >= 2 else ""


def resolve_category(
    *,
    keyword: str = "",
    title: str = "",
    source_category_id: str = "",
    keyword_map: dict | None = None,
    fallback: str = "",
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
        if fragment and fragment in kw:
            return str(cat_id)

    src = _norm(source_category_id)
    if src and not is_parent(src):
        return src

    guessed = _best_leaf_for_title(title)
    if guessed:
        return guessed

    return str(fallback or "")
