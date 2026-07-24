"""
validate.py — Upload-readiness validator for generated eBay rows
===================================================================
Runs *before* the CSV is handed to the user and answers one question:
"Will this row upload to eBay cleanly?"

Every issue explains three things, because a bare error code is useless
to a non-technical seller:
  what   — what was found
  why    — why eBay cares / what breaks if you ignore it
  fix    — the concrete action that resolves it

Public API
----------
    run(rows, settings) -> dict
        {
          "score": int 0-100,                # upload readiness score
          "health": {category: "green"|"yellow"|"red", ...},
          "issues": [Issue, ...],             # most severe first
          "critical_count": int,
          "warning_count": int,
          "can_export": bool,                 # False if any critical issue
        }

Issue shape
-----------
    {
      "id": str,                # stable id, e.g. "title_too_long:3"
      "severity": "critical" | "warning",
      "category": str,          # matches a Project Health card
      "row_index": int | None,  # 1-based row number in the batch (for click-to-navigate)
      "item_id": str | None,    # supplier/seller item id, if known
      "title": str,             # short summary, e.g. "Title exceeds 80 characters"
      "what": str,
      "why": str,
      "fix": str,
    }
"""

from __future__ import annotations

import re
from collections import Counter
from statistics import median

import categories

# ── Categories shown on the Project Health dashboard ──────────────────
CATEGORIES = [
    "required_fields",
    "titles",
    "brand_mpn",
    "item_specifics",
    "category",
    "pricing",
    "duplicates",
    "images",
    "html",
    "policies",
    "csv_structure",
]

_DOES_NOT_APPLY = "does not apply"
_MAX_TITLE = 80
_MIN_TITLE = 10


def _issue(iid, severity, category, title, what, why, fix, row_index=None, item_id=None):
    return {
        "id": iid,
        "severity": severity,
        "category": category,
        "row_index": row_index,
        "item_id": item_id,
        "title": title,
        "what": what,
        "why": why,
        "fix": fix,
    }


def run(rows: list, settings: dict | None = None) -> dict:
    settings = settings or {}
    issues: list[dict] = []

    if not rows:
        return {
            "score": 0,
            "health": {c: "red" for c in CATEGORIES},
            "issues": [],
            "critical_count": 0,
            "warning_count": 0,
            "can_export": False,
        }

    # ── Required top-level columns ───────────────────────────────────
    required_cols = ["Title", "Category", "StartPrice", "Quantity", "PicURL", "Description"]
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or row.get("CustomLabel") or None
        missing = [c for c in required_cols if not str(row.get(c, "")).strip()]
        for col in missing:
            issues.append(_issue(
                f"missing_{col.lower()}:{i}", "critical", "required_fields",
                f"Missing required field: {col}",
                f"Row {i} has no value in the '{col}' column.",
                "eBay's File Exchange rejects rows with required fields left blank — "
                "this listing won't upload at all.",
                f"Open row {i} and fill in {col} before exporting, or remove the item from this batch.",
                row_index=i, item_id=item_id,
            ))

    # ── Titles ────────────────────────────────────────────────────────
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        title = str(row.get("Title", "")).strip()
        if not title:
            continue  # already flagged above
        if len(title) > _MAX_TITLE:
            issues.append(_issue(
                f"title_too_long:{i}", "critical", "titles",
                f"Title exceeds eBay's {_MAX_TITLE}-character limit",
                f"Row {i}'s title is {len(title)} characters: “{title}”",
                "eBay hard-caps listing titles at 80 characters. A longer title is "
                "rejected by File Exchange rather than silently truncated.",
                "Shorten the title — drop the least distinctive word or trim a spec "
                "the buyer can find in the description instead.",
                row_index=i, item_id=item_id,
            ))
        elif len(title) < _MIN_TITLE:
            issues.append(_issue(
                f"title_too_short:{i}", "warning", "titles",
                "Title looks unusually short",
                f"Row {i}'s title is only {len(title)} characters: “{title}”",
                "Short titles rank worse in eBay search and give buyers less confidence "
                "they've found the right part.",
                "Add a distinguishing detail — brand, size, or fitment — so buyers can "
                "find and trust the listing.",
                row_index=i, item_id=item_id,
            ))

    # ── Brand / MPN — default to "Does Not Apply" ───────────────────────
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        for key in ("C:Brand", "C:MPN"):
            val = str(row.get(key, "")).strip()
            if not val:
                issues.append(_issue(
                    f"missing_{key}:{i}", "warning", "brand_mpn",
                    f"{key[2:]} not set",
                    f"Row {i} has no {key[2:]} value.",
                    "eBay requires Brand and MPN on most categories. Buyers also filter "
                    "search results by these fields.",
                    f'We default this to "Does Not Apply" when the supplier doesn\'t '
                    f"provide one — verify that's correct, or fill in the real value if known.",
                    row_index=i, item_id=item_id,
                ))

    # ── Item specifics coverage ─────────────────────────────────────────
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        spec_cols = [k for k in row if k.startswith("C:")]
        if len(spec_cols) < 2:
            issues.append(_issue(
                f"few_specifics:{i}", "warning", "item_specifics",
                "Very few item specifics",
                f"Row {i} only has {len(spec_cols)} item specific(s) filled in.",
                "Listings with rich item specifics rank higher in eBay search and get "
                "flagged less often for 'incomplete listing' warnings.",
                "Open the source listing and copy over any specifics (material, color, "
                "size, fitment) that didn't carry over automatically.",
                row_index=i, item_id=item_id,
            ))

    # ── Category ──────────────────────────────────────────────────────
    # Data-driven: a category is only rejected when the bundled eBay
    # taxonomy KNOWS it's a parent/root node. A confirmed leaf (e.g.
    # Fenders 33644) or an id we haven't catalogued is left alone, so we
    # never false-flag a valid leaf that eBay accepts on upload.
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        cat = str(row.get("Category", "")).strip()
        if not cat:
            continue  # already flagged above
        if categories.is_parent(cat, settings.get("marketplace", "EBAY_US")):
            issues.append(_issue(
                f"parent_category:{i}", "critical", "category",
                "Category is a parent/root ID, not a leaf category",
                f"Row {i} uses category {cat}, which eBay treats as a parent category.",
                "eBay rejects listings posted directly under a parent category "
                "(ErrorCode 107) — items must go in a specific leaf category.",
                "Pick a more specific category for this item type in your config's "
                "category map, or correct it manually before uploading.",
                row_index=i, item_id=item_id,
            ))

    # ── Pricing ───────────────────────────────────────────────────────
    prices: list[float] = []
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        raw = str(row.get("StartPrice", "")).strip()
        try:
            p = float(raw)
        except ValueError:
            issues.append(_issue(
                f"price_not_number:{i}", "critical", "pricing",
                "Price is not a valid number",
                f"Row {i}'s StartPrice is '{raw}'.",
                "eBay requires a numeric price — a malformed value fails the whole row.",
                "Fix the price manually or re-run generation for this item.",
                row_index=i, item_id=item_id,
            ))
            continue
        prices.append(p)
        if p < 0.99:
            issues.append(_issue(
                f"price_too_low:{i}", "critical", "pricing",
                "Price is below eBay's $0.99 minimum",
                f"Row {i} is priced at ${p:.2f}.",
                "eBay's Fixed Price format requires a minimum listing price of $0.99. "
                "Anything lower is rejected outright.",
                "Raise the price above $0.99, or check your pricing formula/margins — "
                "a price this low usually means the source cost was near zero or "
                "misread.",
                row_index=i, item_id=item_id,
            ))

    if len(prices) >= 4:
        m = median(prices)
        for i, row in enumerate(rows, 1):
            raw = str(row.get("StartPrice", "")).strip()
            try:
                p = float(raw)
            except ValueError:
                continue
            if m > 0 and (p > m * 5 or (p < m / 5 and p > 0)):
                issues.append(_issue(
                    f"price_outlier:{i}", "warning", "pricing",
                    "Price looks like an outlier for this batch",
                    f"Row {i} is priced at ${p:.2f}, but the batch's median price is "
                    f"${m:.2f}.",
                    "A price far from the rest of the batch is often a sign of a bad "
                    "source price, a pricing formula edge case, or a data entry mistake.",
                    "Double check this item's source price and pricing formula before "
                    "exporting — it may be correct, but it's worth a look.",
                    row_index=i, item_id=row.get("_seller_item_id"),
                ))

    # ── Duplicate SKUs ────────────────────────────────────────────────
    sku_counts = Counter(str(r.get("CustomLabel", "")).strip() for r in rows if r.get("CustomLabel"))
    dupes = {sku for sku, n in sku_counts.items() if n > 1}
    if dupes:
        for i, row in enumerate(rows, 1):
            sku = str(row.get("CustomLabel", "")).strip()
            if sku in dupes:
                issues.append(_issue(
                    f"dup_sku:{i}", "critical", "duplicates",
                    "Duplicate SKU in this batch",
                    f"Row {i}'s SKU '{sku}' appears {sku_counts[sku]} times in this export.",
                    "eBay requires unique Custom Labels (SKUs) — duplicates cause File "
                    "Exchange to reject or overwrite listings unpredictably.",
                    "Remove the duplicate item from your batch, or re-run generation — "
                    "this usually means the same item number was added twice.",
                    row_index=i, item_id=row.get("_seller_item_id"),
                ))

    # ── Images ────────────────────────────────────────────────────────
    _URL_RE = re.compile(r"^https?://", re.IGNORECASE)
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        pics = str(row.get("PicURL", "")).strip()
        if not pics:
            issues.append(_issue(
                f"no_images:{i}", "critical", "images",
                "No product images",
                f"Row {i} has no image URLs.",
                "eBay requires at least one photo per listing — rows without images "
                "are rejected on upload.",
                "Skip this item, or manually add at least one image URL before "
                "exporting.",
                row_index=i, item_id=item_id,
            ))
            continue
        urls = pics.split("|")
        bad = [u for u in urls if u and not _URL_RE.match(u)]
        if bad:
            issues.append(_issue(
                f"bad_image_url:{i}", "warning", "images",
                "One or more image URLs look malformed",
                f"Row {i} has an image URL that doesn't start with http(s)://: "
                f"'{bad[0][:60]}'.",
                "eBay can't fetch an image from a malformed URL, which leaves the "
                "listing without a photo for that slot.",
                "Check the image URL and replace it, or remove it from the row.",
                row_index=i, item_id=item_id,
            ))
        if len(urls) > 12:
            issues.append(_issue(
                f"too_many_images:{i}", "warning", "images",
                "More than 12 images",
                f"Row {i} has {len(urls)} image URLs.",
                "eBay only accepts up to 12 photos per listing — extras are ignored.",
                "No action needed — extra URLs beyond 12 are simply dropped.",
                row_index=i, item_id=item_id,
            ))

    # ── HTML validity in item specifics ──────────────────────────────
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        for k, v in row.items():
            if k.startswith("C:") and ("<" in str(v) or ">" in str(v)):
                issues.append(_issue(
                    f"html_in_specific:{i}:{k}", "critical", "html",
                    "HTML tags found in an item specific",
                    f"Row {i}'s '{k[2:]}' specific contains raw HTML markup.",
                    "Item specifics must be plain text — eBay rejects rows with markup "
                    "in these fields.",
                    "Remove the HTML tags from this field, or re-run generation — this "
                    "usually comes from a supplier description that wasn't fully cleaned.",
                    row_index=i, item_id=item_id,
                ))

    # ── Shipping / return policy ─────────────────────────────────────
    for i, row in enumerate(rows, 1):
        item_id = row.get("_seller_item_id") or None
        if not str(row.get("ShippingType", "")).strip():
            issues.append(_issue(
                f"no_shipping_type:{i}", "critical", "policies",
                "Missing shipping type",
                f"Row {i} has no ShippingType value.",
                "eBay needs to know how shipping cost is calculated (Flat, Calculated, "
                "or Free) — a blank value causes ErrorCode 37.",
                "Set a shipping type in your shipping policy config and re-generate.",
                row_index=i, item_id=item_id,
            ))
        if not str(row.get("ReturnsAcceptedOption", "")).strip():
            issues.append(_issue(
                f"no_returns:{i}", "warning", "policies",
                "Missing returns policy",
                f"Row {i} has no ReturnsAcceptedOption value.",
                "Buyers see return policy on every listing; some categories require "
                "one to be set to list at all.",
                "Set a returns policy in your config's `returns` section.",
                row_index=i, item_id=item_id,
            ))

    # ── CSV structure (batch-level) ─────────────────────────────────
    col_sets = [frozenset(k for k in r if not k.startswith("_")) for r in rows]
    if len(set(col_sets)) > 1:
        issues.append(_issue(
            "inconsistent_columns", "warning", "csv_structure",
            "Rows don't all share the same columns",
            "Some rows in this batch have different item-specific columns than "
            "others.",
            "This is normal — eBay fills blanks for columns a row doesn't use — but "
            "worth knowing your CSV will have some empty cells.",
            "No action needed — the CSV writer already unions every column across "
            "the batch.",
        ))

    # ── Score + health rollup ─────────────────────────────────────────
    critical = [x for x in issues if x["severity"] == "critical"]
    warning = [x for x in issues if x["severity"] == "warning"]

    # Score: start at 100, subtract weighted penalties per affected row,
    # never below 0. Criticals hurt far more than warnings.
    affected_rows = len(rows)
    crit_penalty = min(70, len({(x["category"], x["row_index"]) for x in critical}) * (70 / max(1, affected_rows)))
    warn_penalty = min(30, len({(x["category"], x["row_index"]) for x in warning}) * (20 / max(1, affected_rows)))
    score = max(0, round(100 - crit_penalty - warn_penalty))

    health: dict[str, str] = {}
    for cat in CATEGORIES:
        cat_crit = any(x["category"] == cat for x in critical)
        cat_warn = any(x["category"] == cat for x in warning)
        health[cat] = "red" if cat_crit else ("yellow" if cat_warn else "green")

    issues.sort(key=lambda x: (0 if x["severity"] == "critical" else 1, x["row_index"] or 0))

    return {
        "score": score,
        "health": health,
        "issues": issues,
        "critical_count": len(critical),
        "warning_count": len(warning),
        "can_export": len(critical) == 0,
    }
