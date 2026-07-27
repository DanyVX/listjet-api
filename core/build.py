"""
build.py — CSV Builder for eBay Lister v6
==========================================
Single responsibility: take processed item data and write two CSV files.

Output 1 — eBay Upload CSV
    Ready to upload directly to ebay.com/sh/reports/uploads
    Columns: ACTION_COL, CustomLabel, Category, Title, Description,
             Format, Duration, StartPrice, Quantity, Location, Country,
             PostalCode, DispatchTimeMax, PicURL, ConditionID,
             ShippingType, ShippingService-1:Option, ShippingService-1:Cost,
             ShippingService-1:AdditionalCost, ShippingService-1:Priority,
             ReturnsAcceptedOption, ReturnsWithinOption,
             ShippingCostPaidByOption, RefundOption, C:* item specifics

Output 2 — Swyft Pre-Listing CSV
    Matches your C.P.W sheet column order exactly.
    Columns: #, SKU, STATUS, ITEM TITLE, Seller Item ID, eBay Item #
    eBay Item # is blank — filled in later by merge.py after upload.
    STATUS is set to PENDING until listing is confirmed live.

Public API
----------
    build_row(summary, detail, settings)  -> dict
        Build a single eBay upload row dict from API data + settings.

    save_ebay_csv(rows, settings)         -> str
        Write the eBay upload CSV. Returns the file path.

    save_swyft_csv(rows, settings)        -> str
        Write the Swyft pre-listing CSV. Returns the file path.

    save_both(rows, settings)             -> tuple[str, str]
        Convenience wrapper: calls both save functions.
        Returns (ebay_csv_path, swyft_csv_path).

Dependencies
------------
    config.py    — all constants and column definitions
    pricing.py   — calculate(supplier_price) -> dict
    describe.py  — build_description(title, brand, specifics, condition) -> str
"""

from __future__ import annotations

import csv
import io
import os
import re
from datetime import datetime
from typing import Optional

import config
import ai_writer
import pricing
import describe
import search
import categories


# ═══════════════════════════════════════════════════════════════════
#  INTERNAL HELPERS
# ═══════════════════════════════════════════════════════════════════

_TITLE_FORBIDDEN = re.compile(r'[!@#$%^*()?<>{}\[\]\\|;]')


def _strip_html(text: str) -> str:
    """Remove HTML tags and decode common entities."""
    if not text:
        return ""
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"<[^>]*$", "", text, flags=re.DOTALL)
    text = text.replace("<", "").replace(">", "")
    for entity, char in [
        ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&nbsp;", " "),
        ("&quot;", '"'), ("&#39;", "'"), ("&rsquo;", "'"), ("&lsquo;", "'"),
        ("&rdquo;", '"'), ("&ldquo;", '"'), ("&ndash;", "–"),
        ("&mdash;", "—"), ("&hellip;", "..."),
    ]:
        text = text.replace(entity, char)
    text = re.sub(r"&[a-zA-Z]{2,8};", " ", text)
    return re.sub(r" +", " ", text.replace("\n", " ").replace("\r", " ").replace("\t", " ")).strip()


def _clean(val) -> str:
    """Strip HTML, normalise whitespace, remove double-quotes."""
    s = _strip_html(str(val)) if val is not None else ""
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ").replace('"', "'")
    return re.sub(r" {2,}", " ", s).strip()


# ═══════════════════════════════════════════════════════════════════
#  SEO TITLE GENERATION  (Phase 4)
#  Composes a fresh, keyword-optimised title instead of lightly
#  reformatting the supplier's own listing title. Order front-loads the
#  terms buyers actually search for (year/fitment, brand, part type,
#  position, distinguishing attribute), de-duplicates words, and never
#  exceeds eBay's 80-character title limit.
# ═══════════════════════════════════════════════════════════════════

_YEAR_RANGE_RE = re.compile(r'((?:19|20)\d{2})\s*[-–]\s*((?:19|20)\d{2})|\b((?:19|20)\d{2})\b')
_SIDE_PAIR_RE   = re.compile(r'\bLH\b.*\bRH\b|\bRH\b.*\bLH\b|\bpair\b|\bset of 2\b|\bboth sides?\b', re.IGNORECASE)
_SIDE_DRIVER_RE = re.compile(r'\bdriver\b|\bLH\b|\bleft\b', re.IGNORECASE)
_SIDE_PASS_RE   = re.compile(r'\bpassenger\b|\bRH\b|\bright\b', re.IGNORECASE)
_POS_FRONT_RE   = re.compile(r'\bfront\b', re.IGNORECASE)
_POS_REAR_RE    = re.compile(r'\brear\b', re.IGNORECASE)

_TITLE_NOISE_RE = re.compile(
    r'\b(for|fits?|new|brand|oem|replacement|capa|certified|genuine|'
    r'quality|premium|direct\s*fit|ready\s*to\s*paint|assembly|unit|'
    r'style|item|part|w/?|with)\b',
    re.IGNORECASE,
)

_MOTORS_LEFTOVER_SYNONYMS_RE = re.compile(
    r'\b(left|right|lh|rh|driver|passenger|truck)\b', re.IGNORECASE,
)
# ^ Words that indicate a concept the extractors already captured into its
# own slot (position, body style), but might not be the exact word that
# ended up in the composed slot text — the source can say "Left"/"LH"
# while _extract_position() always composes the canonical "Driver Side",
# or say "Truck" while _extract_body_style() only recognises "Pickup" (its
# eBay-standard term). Left in the Part Type leftover text, these read as
# confusing, redundant fragments ("...Headlight Left Housing...",
# "...Bumper Cover Truck..."). Deliberately excludes "side" alone — a part
# can legitimately be called "Side Mirror"/"Side Marker Light", so
# stripping it unconditionally would eat real part-type words.

_MODEL_STOP_WORDS = {
    "for", "fits", "fit", "new", "brand", "oem", "replacement", "capa",
    "certified", "genuine", "quality", "premium", "assembly", "unit",
    "style", "front", "rear", "left", "right", "driver", "passenger",
    "upper", "lower", "lh", "rh", "pair", "primed", "painted", "chrome",
    "black", "textured", "unpainted", "with", "w/", "side", "sedan",
    "coupe", "suv", "truck", "van", "pickup",
    "halogen", "led", "xenon", "hid",
}

_ATTR_SPEC_KEYS = ["Surface Finish", "Finish", "Material", "Color"]
_ATTR_WORDS = [
    # Lighting-technology words checked first — for a headlight/tail light,
    # "Halogen"/"LED"/"Xenon" is what buyers search on, not the housing
    # colour, and _extract_attribute() returns its first match.
    "halogen", "led", "xenon", "hid",
    "primed", "painted", "chrome", "black", "textured", "unpainted", "powder coated",
]

# Part types that always come in a mirror-image left/right pair — for
# these, Position (Driver Side/Passenger Side) reads more naturally as a
# trailing qualifier than front-loaded, since buyers typically search the
# part itself first ("halogen headlight for my Camry") and narrow by side
# after. Body panels (bumpers, fenders) keep Position at the front — front
# vs. rear is a primary distinguishing trait there, not an afterthought.
_LR_PAIR_PART_RE = re.compile(
    r'\b(head\s*light|head\s*lamp|tail\s*light|tail\s*lamp|mirror|'
    r'fog\s*light|turn\s*signal|marker\s*light|door\s*handle)\b',
    re.IGNORECASE,
)

# Promo junk that hurts eBay search ranking (Cassini penalises keyword
# spam, and buyers don't search these words) — stripped before any title
# composition. Distinct from _TITLE_NOISE_RE, which holds words that are
# merely low-value; these are actively harmful.
_PROMO_JUNK_RE = re.compile(
    r'\b(l@@k|look|wow|hot|rare|must\s*see|nr|no\s*reserve|'
    r'free\s*ship(ping)?|fast\s*ship(ping)?|cheap|sale|deal|bargain|'
    r'best\s*(price|offer|deal)|amazing|awesome|beautiful|nice|great|'
    r'a\+{1,3}|100%\s*(new|genuine|authentic))\b[!]*',
    re.IGNORECASE,
)

# High-value item specifics for GENERAL eBay titles, in the order buyers
# tend to qualify their searches ("iphone 13 case blue silicone",
# "yoga mat 6mm extra thick"). Values are appended after brand/model/
# product-type until the 80-char budget runs out.
_GENERAL_SPEC_KEYS = [
    "Model", "Model Number", "Type", "Size", "US Shoe Size", "Screen Size",
    "Capacity", "Storage Capacity", "Color", "Colour", "Material", "Style",
    "Compatible Model", "Compatible Brand", "Connectivity", "Wattage",
    "Band Size", "Unit Quantity",
]

_SPEC_VALUE_JUNK = ("does not apply", "n/a", "na", "unknown", "unbranded",
                    "various", "see description", "multicolor", "multi")


def _seo_attributes(specifics: dict, limit: int = 3) -> list[str]:
    """
    Pull up to `limit` short, search-relevant attribute values from the
    item specifics for a general-eBay title (size, colour, material,
    capacity, ...). Long values and filler like "Does Not Apply" are
    skipped — every character in the 80-char budget has to earn its place.
    """
    lower_map = {str(k).lower(): v for k, v in (specifics or {}).items()}
    out, seen = [], set()
    for key in _GENERAL_SPEC_KEYS:
        v = str(lower_map.get(key.lower(), "")).strip()
        if not v or len(v) > 20:
            continue
        if v.lower() in _SPEC_VALUE_JUNK:
            continue
        if v.lower() in seen:
            continue
        seen.add(v.lower())
        out.append(v)
        if len(out) >= limit:
            break
    return out


def _clean_title_source(raw: str) -> str:
    """Strip HTML/forbidden characters and promo junk before parsing a
    title for SEO generation."""
    t = _clean(raw)
    t = _TITLE_FORBIDDEN.sub(" ", t)
    t = _PROMO_JUNK_RE.sub(" ", t)
    return re.sub(r" {2,}", " ", t).strip()


def _extract_year(source: str) -> str:
    m = _YEAR_RANGE_RE.search(source)
    if m and m.group(1) and m.group(2):
        return f"{m.group(1)}-{m.group(2)}"

    # No explicit "2015-2017" style range — titles sometimes list each
    # covered year separately ("2015 2016 2017 Toyota Camry"). Collapse
    # those into a range instead of only keeping the first one.
    years = sorted({int(y) for y in re.findall(r'\b(19\d{2}|20\d{2})\b', source)})
    if not years:
        return ""
    if len(years) == 1:
        return str(years[0])
    return f"{years[0]}-{years[-1]}"


def _extract_position(source: str) -> str:
    front_rear = "Front" if _POS_FRONT_RE.search(source) else "Rear" if _POS_REAR_RE.search(source) else ""
    if _SIDE_PAIR_RE.search(source):
        side = "Pair"
    elif _SIDE_DRIVER_RE.search(source):
        side = "Driver Side"
    elif _SIDE_PASS_RE.search(source):
        side = "Passenger Side"
    else:
        side = ""
    return " ".join(p for p in (front_rear, side) if p)


def _extract_model(source: str, brand: str) -> str:
    """Best-effort model guess: word(s) immediately following the brand
    name, stopping at the first noise/position/year word so we don't
    swallow unrelated parts of the title."""
    if not brand:
        return ""
    m = re.search(rf'\b{re.escape(brand)}\b', source, re.IGNORECASE)
    if not m:
        return ""
    words = []
    for raw_word in source[m.end():].split()[:3]:
        bare = re.sub(r'[^A-Za-z0-9\-]', '', raw_word).lower()
        # Stop at a lone year ("2016") AND a year range ("2016-2017") —
        # missing the range form let a fitment year get swallowed into
        # the guessed model, e.g. model="Civic 2016-2017" instead of
        # "Civic", which then duplicated the Year slot in the title.
        if not bare or bare in _MODEL_STOP_WORDS or re.fullmatch(r'(?:(?:19|20)\d{2})(?:-(?:19|20)\d{2})?', bare):
            break
        candidate = words + [raw_word.strip(",.")]
        # Cap length on a WORD boundary — a character slice would emit
        # fragments like "Pick" from "Pickguard" that then survive
        # dedup against the full word.
        if len(" ".join(candidate)) > 24:
            break
        words = candidate
    return " ".join(words)


_ATTR_ACRONYMS = {"led", "hid"}  # .title() would render these "Led"/"Hid"


def _extract_attribute(source: str, specifics: dict) -> str:
    for k in _ATTR_SPEC_KEYS:
        v = (specifics or {}).get(k, "")
        if v and v.strip().lower() not in ("does not apply", "n/a", "unknown", ""):
            return v.strip()
    low = source.lower()
    for w in _ATTR_WORDS:
        if w in low:
            return w.upper() if w in _ATTR_ACRONYMS else w.title()
    return ""


_BODY_STYLE_RE = re.compile(
    r'\b(coupe|sedan|hatchback|wagon|convertible|suv|crossover|pickup|'
    r'van|minivan|crew\s*cab|extended\s*cab|regular\s*cab|super\s*cab|'
    r'double\s*cab|quad\s*cab)\b',
    re.IGNORECASE,
)


def _extract_body_style(source: str) -> str:
    """
    Return the vehicle body style(s) mentioned in the title (e.g. "Coupe
    Sedan" when a part fits both, or "SUV"), title-cased and de-duplicated
    in the order they appear. This is fitment info, not part of the Part
    Type slot — it belongs at the end of the Motors title as its own
    comma segment, same as the finish/attribute.
    """
    seen, out = set(), []
    for m in _BODY_STYLE_RE.finditer(source):
        key = re.sub(r'\s+', ' ', m.group(0).lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(_title_case_words(m.group(0)))
    return " ".join(out)


def _dedupe_words(text: str) -> str:
    """Remove case-insensitive duplicate words, keeping first occurrence."""
    seen, out = set(), []
    for w in text.split():
        key = w.lower().strip(".,")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(w)
    return " ".join(out)


def _title_case_words(phrase: str) -> str:
    """Title-case a phrase while preserving acronyms/model codes as-is."""
    out = []
    for w in phrase.split():
        if (w.isupper() and len(w) > 1) or any(c.isdigit() for c in w):
            out.append(w)
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)


def _fit_to_limit(title: str, limit: int = 80) -> str:
    """Trim to eBay's title length limit without cutting a word in half."""
    if len(title) <= limit:
        return title
    truncated = title[:limit]
    if " " in truncated:
        truncated = truncated[:truncated.rfind(" ")]
    return truncated.rstrip(",").strip()


def _enrich_with_source_words(title: str, source: str, limit: int = 80) -> str:
    """
    Append distinguishing words from the supplier's title that the composed
    title doesn't already carry (specs like "10W", colours, sizes, model
    codes), up to the length limit.

    This is what keeps the generator supplier-agnostic: auto-parts titles
    get their specificity from the Year/Brand/Model slots, but a generic
    product ("wireless charger", "yoga mat") has none of those — without
    this step every item in a batch would collapse to the bare keyword and
    an identical title.
    """
    have = {w.lower().strip(".,") for w in title.split()}
    # A composed year range ("2015-2017") already covers the individual
    # years the supplier listed one by one — don't re-append them.
    for token in list(have):
        m = re.fullmatch(r'((?:19|20)\d{2})-((?:19|20)\d{2})', token)
        if m:
            have.update(str(y) for y in range(int(m.group(1)), int(m.group(2)) + 1))
    for raw_word in source.split():
        word = raw_word.strip(".,/")
        bare = word.lower()
        if not bare or bare in have:
            continue
        if _TITLE_NOISE_RE.fullmatch(word):
            continue
        # Skip pure-punctuation leftovers and single letters
        if not re.search(r"[a-z0-9]", bare) or len(bare) < 2:
            continue
        candidate = f"{title} {word}"
        if len(candidate) > limit:
            break
        title = candidate
        have.add(bare)
    return title


def _motors_part_type_fallback(source: str, make: str, model: str, year: str,
                               position: str, body_style: str, attribute: str) -> str:
    """
    Derive the Part Type slot from the raw title when no search keyword
    is available (item-number mode has no keyword field at all). Strips
    noise words AND everything this generator already extracts into its
    own slot — year, make, model, position, body style, finish/attribute
    — not just generic filler.

    Without stripping those, leftover fragments ("Honda Civic", "Coupe
    Sedan", "Primed", a dangling "-" left behind when a year range gets
    torn apart) leak into Part Type and then duplicate the Year/Make/
    Model/body-style/attribute segments when _compose_motors_title()
    joins everything together.
    """
    text = _TITLE_NOISE_RE.sub(" ", source)
    # Strip the exact extracted year token first (as one unit, so a
    # range like "2016-2017" doesn't leave its hyphen stranded the way
    # stripping "2016" and "2017" separately would), then mop up any
    # other lone years the extractor didn't pick.
    if year:
        text = re.sub(re.escape(year), " ", text, flags=re.IGNORECASE)
    text = re.sub(r'\b(?:19|20)\d{2}\b', " ", text)
    for phrase in (make, model, position, body_style, attribute):
        for word in (phrase or "").split():
            text = re.sub(rf'\b{re.escape(word)}\b', " ", text, flags=re.IGNORECASE)
    # Also strip synonym words for position/body-style that the source may
    # have used instead of the canonical word already stripped above (see
    # _MOTORS_LEFTOVER_SYNONYMS_RE) — safe unconditionally, since any of
    # these appearing at all means position/body_style already captured
    # the concept, so a leftover match here is always redundant, never a
    # legitimate part-type word.
    text = _MOTORS_LEFTOVER_SYNONYMS_RE.sub(" ", text)
    # Collapse punctuation a removed word leaves stranded between spaces
    # (e.g. the "-" from a torn-apart year range).
    text = re.sub(r'(?<!\w)[-/](?!\w)', " ", text)
    # Second-layer guard, not just belt-and-suspenders: a compound make is
    # matched and stripped as one atomic string above, so this shouldn't
    # fire in the normal case — but if a make ever gets added to
    # _VEHICLE_MAKES without its hyphenated form (the exact gap that let
    # "Mercedes-Benz" strip down to a stray "-Benz" before this file added
    # it), this still catches the dangling "-Word" it would otherwise leave.
    text = re.sub(r'(^|\s)-(?=\w)', r'\1', text)
    return re.sub(r"\s{2,}", " ", text).strip()


def _compose_motors_title(part_type: str, position: str, year: str, make: str,
                          model: str, attribute: str, body_style: str = "",
                          limit: int = 80) -> str:
    """
    Fixed eBay Motors title template (locked format — do not change the
    slot order or connector wording without an explicit request):

      {Position} {Part Type} Compatible with {Year} {Make} {Model}, {Attribute}, {Body Style}

    e.g. "Front Bumper Cover Compatible with 2006-2008 Honda Civic, Primed, Coupe"

    Exception, by explicit request: for a part that always comes in a
    mirror-image left/right pair (see _LR_PAIR_PART_RE — headlights, tail
    lights, mirrors, ...), Position moves to a trailing segment instead of
    leading, and Attribute leads with Part Type:

      {Attribute} {Part Type} Compatible with {Year} {Make} {Model}, {Position}, {Body Style}

    e.g. "Halogen Headlight Compatible with 2018-2020 Toyota Camry, Driver Side"

    Body panels (bumpers, fenders, ...) are unaffected — front vs. rear is
    a primary distinguishing trait for those, so Position stays front-
    loaded there.

    "Compatible with" is used unless it would push the title past the
    80-character limit, in which case the shorter "For" is used instead.
    Slots that don't apply (no year found, no finish specifics, no body
    style mentioned, ...) simply drop out — nothing is padded or invented.
    """
    lr_pair = bool(_LR_PAIR_PART_RE.search(part_type))

    def _build(connector: str) -> str:
        # Position and part type can share a word ("Driver Side" + "Side
        # Mirror") — dedupe the head only, so "Side" isn't repeated, but
        # never touch the fitment/attribute segments below.
        lead = attribute if lr_pair else position
        head = _dedupe_words(" ".join(p for p in (lead, part_type) if p))
        fit  = " ".join(p for p in (year, make, model) if p)
        pieces = [p for p in (head, connector if fit else "", fit) if p]
        title = " ".join(pieces)
        trail = (position, body_style) if lr_pair else (attribute, body_style)
        tail = ", ".join(p for p in trail if p)
        if tail:
            title = f"{title}, {tail}" if title else tail
        return title.strip()

    title = _build("Compatible with")
    if len(title) > limit:
        title = _build("For")
    return _fit_to_limit(title, limit)


def generate_seo_title(raw_title: str, keyword: str, brand: str, specifics: dict) -> str:
    """
    Build a new, search-optimised title from extracted attributes rather
    than lightly rewording the supplier's own title. Works for any
    supplier/niche — nothing here assumes auto parts.

    Two compositions, chosen by the selected marketplace:
      - eBay Motors: the fixed template in _compose_motors_title() —
        Position + Part type, "Compatible with" (or "For") the vehicle
        fitment, then the finish/attribute — the way parts buyers search.
      - General eBay: Brand -> Model -> Product type -> up to three
        high-value item specifics (size, colour, material, capacity, ...),
        then enriched with any distinguishing words from the supplier's
        title that didn't make it in — brand/product-first, the way
        everyone else searches.
    Slots that don't apply to the item simply drop out, and promo junk
    ("WOW", "L@@K", "free shipping") is stripped before composition.
    Every word is deduplicated case-insensitively and the result never
    exceeds eBay's 80-character title limit.
    """
    source = _clean_title_source(raw_title)
    motors = getattr(config, "SITE_ID", "US") == "eBayMotors"

    model = _extract_model(source, brand)
    part_type = (keyword or "").strip()

    if motors:
        # Item-number mode has no search keyword, so part_type always
        # falls back to the source title here — compute year/position
        # FIRST so the fallback can strip them out (plus make/model), not
        # just generic noise words. Without this, leftover fragments like
        # "Honda Civic" or a dangling "-" from a torn-apart year range
        # leaked into the Part Type slot and duplicated the Year/Make/
        # Model slot in the composed title.
        year       = _extract_year(source)
        position   = _extract_position(source)
        attribute  = _extract_attribute(source, specifics)
        body_style = _extract_body_style(source)
        if not part_type:
            part_type = _motors_part_type_fallback(source, brand, model, year, position, body_style, attribute)
        part_type = _title_case_words(part_type)
        # Fixed template — no free-form enrichment pass afterwards, so the
        # locked format is never altered by appended source-title words.
        return _compose_motors_title(part_type, position, year, brand, model, attribute, body_style)

    if not part_type:
        # No configured keyword to fall back on — better than a blank slot.
        part_type = _TITLE_NOISE_RE.sub(" ", source)
        part_type = re.sub(r"\s{2,}", " ", part_type).strip()
    part_type = _title_case_words(part_type)

    # General eBay US: buyers search brand + product first, then qualify
    # with the attributes that narrow the match — model, size, colour,
    # material, capacity — pulled from the item specifics rather than
    # guessed from the title.
    parts = [brand, model, part_type]
    parts += _seo_attributes(specifics)

    title = " ".join(p.strip() for p in parts if p and p.strip())
    title = _dedupe_words(title)
    title = re.sub(r"\s{2,}", " ", title).strip()

    if not title:
        title = _title_case_words(source) or "Quality Item"

    title = _enrich_with_source_words(title, source)

    return _fit_to_limit(title)


# Category selection now lives in categories.resolve_category(), which also
# prefers the source item's real eBay category and knows leaf vs. parent.


def _resolve_condition(detail: Optional[dict]) -> str:
    """Map eBay condition string to a ConditionID value."""
    if not detail:
        return "1000"
    raw = (detail.get("condition") or "New").lower()
    if "used" in raw or "pre-owned" in raw:
        return "3000"
    if "parts" in raw or "not working" in raw:
        return "7000"
    if "seller refurb" in raw:
        return "2500"
    if "certified" in raw:
        return "2000"
    return "1000"


def _condition_label(cond_id: str) -> str:
    """Human-readable label for a ConditionID."""
    return {
        "1000": "New",
        "1500": "New Other",
        "2000": "Certified Refurbished",
        "2500": "Seller Refurbished",
        "3000": "Used",
        "4000": "Very Good",
        "5000": "Good",
        "6000": "Acceptable",
        "7000": "For Parts or Not Working",
    }.get(cond_id, "New")


def _extract_photos(summary: dict, detail: Optional[dict]) -> str:
    """Build pipe-separated photo URL string (max 12 images)."""
    seen:   set  = set()
    photos: list = []

    if detail:
        urls = [detail.get("image", {}).get("imageUrl", "")]
        urls += [img.get("imageUrl", "") for img in detail.get("additionalImages", [])]
        for u in urls:
            u = (u or "").strip()
            if u and u not in seen:
                seen.add(u)
                photos.append(u)
    elif summary.get("image"):
        u = summary["image"].get("imageUrl", "")
        if u:
            photos.append(u)

    return "|".join(p.replace(" ", "%20") for p in photos[:12])


def _extract_specifics(detail: Optional[dict]) -> dict:
    """
    Extract item specifics from localizedAspects.
    Returns dict with C: prefixed keys for eBay CSV columns,
    and a clean dict (no prefix) for describe.py.
    """
    csv_specifics  = {}   # C:Name → value  (for eBay CSV columns)
    desc_specifics = {}   # Name   → value  (for describe.py)

    if not detail:
        return csv_specifics, desc_specifics

    # Specifics that belong to the source seller's logistics — never copy these
    _SKIP_SPECIFICS = {
        "anticipated ship out time",
        "handling time",
        "ship out time",
        "shipping time",
        "california prop 65 warning",
        "prop 65 warning",
        "proposition 65",
    }

    upc_written = False  # ensure only one UPC entry
    mpn_written = False  # true once a real (non-blank) MPN value is captured

    for spec in detail.get("localizedAspects", []):
        name  = spec.get("name", "").replace("*", "").strip()
        value = _clean(spec.get("value", ""))
        value = re.sub(r"<[^>]+>", "", value).strip()
        value = re.sub(r"&[a-zA-Z]{2,8};", " ", value).strip()

        if name.lower() in _SKIP_SPECIFICS:
            continue

        # UPC — always write "Does Not Apply" and only once
        if name.upper() == "UPC":
            if not upc_written:
                csv_specifics["C:UPC"] = "Does Not Apply"
                desc_specifics["UPC"]  = "Does Not Apply"
                upc_written = True
            continue

        # MPN — keep the supplier's real value when they provide one;
        # falls back to "Does Not Apply" below only if they never do.
        if name.upper() == "MPN":
            if value and not mpn_written:
                csv_specifics["C:MPN"] = value[:65]
                desc_specifics["MPN"]  = value[:65]
                mpn_written = True
            continue

        if name and value and "<" not in value and ">" not in value:
            csv_specifics[f"C:{name}"] = value[:65]
            desc_specifics[name]       = value[:65]

    # If no UPC came from the source at all, still set it
    if not upc_written:
        csv_specifics["C:UPC"] = "Does Not Apply"
        desc_specifics["UPC"]  = "Does Not Apply"

    # Same for MPN — eBay expects the field filled even when the supplier
    # doesn't provide a real manufacturer part number.
    if not mpn_written:
        csv_specifics["C:MPN"] = "Does Not Apply"
        desc_specifics["MPN"]  = "Does Not Apply"

    return csv_specifics, desc_specifics


_VEHICLE_MAKES = [
    "Honda", "Toyota", "Ford", "Chevrolet", "Chevy", "Dodge", "Nissan",
    "Hyundai", "Kia", "Subaru", "Mazda", "BMW", "Mercedes-Benz", "Mercedes",
    "MB", "Audi", "Volkswagen", "VW", "Jeep", "Ram", "GMC", "Buick",
    "Cadillac", "Lincoln", "Lexus", "Acura", "Infiniti", "Mitsubishi",
    "Volvo", "Jaguar", "Land Rover", "Porsche", "Tesla", "Chrysler",
    "Plymouth", "Pontiac", "Saturn", "Oldsmobile", "Mercury", "Hummer",
    "Isuzu", "Scion", "Suzuki", "Daewoo", "Geo",
    # Commercial / heavy-truck makes — a smaller slice of listings than
    # passenger vehicles, but a miss here isn't a cosmetic gap the way it
    # is for a passenger make: with no match, _extract_vehicle_make()
    # returns "", the Motors title template drops the whole Year/Make/
    # Model fitment segment, and the listing goes out looking like a
    # generic part with no vehicle fitment named at all.
    "Kenworth", "Freightliner", "Peterbilt", "International", "Hino",
]

# Longest-first match order so a compound name is preferred over a shorter
# one it contains — "Mercedes-Benz" must be tried before "Mercedes", or the
# scan below matches "Mercedes" first (it's a substring of the compound)
# and the caller strips only that fragment later, leaving a dangling
# "-Benz" behind. Same reasoning applies to "Land Rover" vs any future
# shorter alias.
_VEHICLE_MAKES_MATCH_ORDER = sorted(_VEHICLE_MAKES, key=len, reverse=True)


def _extract_brand(detail: Optional[dict], title: str) -> str:
    """Try to extract the brand/make from item specifics or title."""
    if detail:
        for spec in detail.get("localizedAspects", []):
            if spec.get("name", "").lower() in ("brand", "make", "manufacturer"):
                return _clean(spec.get("value", ""))
    # Fallback: first known make that appears in the title as a whole word.
    # Word-boundary match, not substring containment — a naive `in` check
    # here would let a short alias like "MB" false-positive inside an
    # unrelated word ("Number", "Chamber") the same way a bare Mazda model
    # "2" once matched "Set of 2" and mislabeled the part as a Mazda.
    for make in _VEHICLE_MAKES_MATCH_ORDER:
        if re.search(rf'\b{re.escape(make)}\b', title, re.IGNORECASE):
            return make
    return ""


def _extract_vehicle_make(source: str, specifics: dict) -> str:
    """
    Return the vehicle a part FITS (e.g. "Honda") — NOT the aftermarket
    parts manufacturer eBay's Brand/Manufacturer aspect usually carries
    for replacement parts (e.g. "Evan Fischer", "TYC", "Dorman", "Depo").
    Buyers search auto parts by the vehicle they own, not by a generic
    replacement-parts label, so this — not _extract_brand() — is what
    should feed the Motors title's Brand slot and the description's
    "Fits:" line.
    """
    specifics = specifics or {}
    for key in ("Make", "Vehicle Make", "Compatible Make"):
        v = str(specifics.get(key, "")).strip()
        if v and v.lower() not in ("does not apply", "n/a", "unknown", ""):
            return v
    for make in _VEHICLE_MAKES_MATCH_ORDER:
        if re.search(rf'\b{re.escape(make)}\b', source, re.IGNORECASE):
            return make
    return ""


def _qv(val) -> str:
    """Quote a value for CSV output."""
    s = _clean(str(val)) if val is not None else ""
    return f'"{s}"'


def _qv_html(val) -> str:
    """Quote HTML content for CSV — preserves tags, collapses newlines."""
    s = str(val) if val is not None else ""
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace('"', '""')
    return f'"{s}"'


def _slug(keyword: str) -> str:
    """Create a filename-safe slug from keyword."""
    return re.sub(r"[^a-z0-9]+", "_", keyword.lower())[:25].strip("_")


# ── Output folder paths (config-driven; LISTJET_OUTPUT_DIR overrides root) ──
_HERE  = os.path.dirname(os.path.abspath(__file__))
_ROOT  = os.getenv("LISTJET_OUTPUT_DIR") or os.path.join(_HERE, "..")
DIR_UPLOADS = os.path.join(_ROOT, getattr(config, "DIR_UPLOADS_NAME",  "output/uploads"))
DIR_SWYFT   = os.path.join(_ROOT, getattr(config, "DIR_TRACKING_NAME", "output/tracking"))

def _ensure_dirs():
    for d in (DIR_UPLOADS, DIR_SWYFT):
        os.makedirs(d, exist_ok=True)


def _pricing_config() -> dict:
    """
    Map the user's configured pricing settings (config.json / web form ->
    config.py globals) onto pricing.calculate()'s parameter names.

    Without this, calculate() falls back to its DEFAULT_CONFIG — the
    original single-supplier deployment's personal fee stack (20% Liberis
    financing cut, 10% sales tax, 3% ads) — silently ignoring whatever the
    customer set in their pricing panel and never matching the price
    preview the web UI shows them.

    Both formulas solve P = (cost_basis + flat_offset) / (1 - fee_stack),
    they just name things differently:
      source_buffer (multiplier, 1.05 = +5%)  ->  tax_rate (additive, 0.05)
      price_offset  (flat $ on cost basis)    ->  ebay_fixed_fee
      marketplace_fee / ad_rate / other_deduction / target_profit
                                              ->  ebay_fee_rate / ad_rate /
                                                  liberis_rate / target_margin
    """
    return {
        "strategy":      str(getattr(config, "PRICING_STRATEGY", "multiplier")),
        "multiplier":    float(getattr(config, "PRICE_MULTIPLIER", 2.0)),
        "ebay_fee_rate": float(getattr(config, "EBAY_FEE", 0.1325)),
        "ad_rate":       float(getattr(config, "AD_RATE", 0.0)),
        "liberis_rate":  float(getattr(config, "LIBERIS", 0.0)),
        "target_margin": float(getattr(config, "TARGET_PROFIT", 0.15)),
        "tax_rate":      max(0.0, float(getattr(config, "SALES_TAX_BUFFER", 1.0)) - 1.0),
        "ebay_fixed_fee": float(getattr(config, "PRICE_OFFSET", 0.30)),
    }


def _source_price(summary: dict, detail: Optional[dict]) -> float:
    """Return the supplier's listed price, preferring the full detail record."""
    if detail and detail.get("price"):
        try:
            return float(detail["price"].get("value", 0))
        except (TypeError, ValueError):
            return 0.0
    if summary.get("price"):
        try:
            return float(summary["price"].get("value", 0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


# ═══════════════════════════════════════════════════════════════════
#  PUBLIC: CONFIDENCE GATE  (Phase 6 — reject weak/incomplete matches)
# ═══════════════════════════════════════════════════════════════════

_MIN_TITLE_WORDS = 3
_MIN_KEYWORD_OVERLAP = 0.5  # at least half of the search keyword's words must appear in the title


def assess_confidence(summary: dict, detail: Optional[dict], settings: dict) -> dict:
    """
    Decide whether a supplier item is trustworthy enough to turn into a
    listing at all. It is better to skip an item than to publish a listing
    built from missing, contradictory, or irrelevant source data.

    Returns
    -------
    dict: {"ok": bool, "score": float 0..1, "reasons": list[str]}
        reasons is always populated when ok is False, explaining exactly
        why the item was rejected (surfaced in pipeline logs).
    """
    reasons: list[str] = []
    src = detail or summary
    title = _clean(src.get("title") or "")

    if not title or len(title.split()) < _MIN_TITLE_WORDS:
        reasons.append("title missing or too short to describe the item")

    price = _source_price(summary, detail)
    if price <= 0:
        reasons.append("no usable supplier price")

    photos = _extract_photos(summary, detail)
    if not photos:
        reasons.append("no product images")

    if detail is not None and not detail.get("categoryId"):
        reasons.append("no eBay category returned")

    keyword = str(settings.get("keyword") or "").strip().lower()
    if keyword and title:
        kw_words = [w for w in re.findall(r"[a-z0-9]+", keyword) if len(w) > 2]
        if kw_words:
            title_l = title.lower()
            hits = sum(1 for w in kw_words if re.search(rf"\b{re.escape(w)}\b", title_l))
            overlap = hits / len(kw_words)
            if overlap < _MIN_KEYWORD_OVERLAP:
                reasons.append(
                    f"title doesn't look like a '{settings.get('keyword')}' match "
                    f"({hits}/{len(kw_words)} keyword words present)"
                )

        blocked = search._get_blocked_words(keyword)  # noqa: SLF001 — same-package reuse
        if blocked and title:
            hit = next((b for b in blocked if b in title.lower()), None)
            if hit:
                reasons.append(f"title contains excluded term '{hit}' (likely a sub-part/accessory)")

    if price > 0:
        price_result = pricing.calculate(price, _pricing_config())
        if not price_result["viable"]:
            reasons.append(f"price not viable: {price_result['reason']}")

    ok = not reasons
    # Rough confidence score for logging/telemetry — not used for the gate
    # itself (the gate is all-or-nothing on `reasons`), but useful signal.
    checks = 5
    score = round(max(0, checks - len(reasons)) / checks, 2)
    return {"ok": ok, "score": score, "reasons": reasons}


# ═══════════════════════════════════════════════════════════════════
#  PUBLIC: BUILD ROW
# ═══════════════════════════════════════════════════════════════════

def build_row(summary: dict, detail: Optional[dict], settings: dict) -> dict:
    """
    Build a single eBay upload row dict from API data and run settings.

    Parameters
    ----------
    summary  : Item summary dict from search.py
    detail   : Full item detail dict from search.py (may be None)
    settings : Settings dict from main.py (keyword, quantity, location, etc.)

    Returns
    -------
    dict
        Keys match eBay File Exchange column names.
        Also includes:
            _seller_item_id  — supplier's item ID (for dedupe + Swyft CSV)
            _source_price    — original supplier price (float)
            _listing_price   — your calculated listing price (float)
    """
    src = detail or summary
    raw_title = src.get("title") or ""

    # ── Item specifics ───────────────────────────────────────────────
    csv_specifics, desc_specifics = _extract_specifics(detail)

    # ── Brand ────────────────────────────────────────────────────────
    # Extracted from the supplier's raw title/specifics before we replace
    # the title text, since brand detection scans for known make names.
    brand = _extract_brand(detail, _clean(raw_title))

    # The Brand slot used in the TITLE and description is not always the
    # same thing as _extract_brand()'s result. On eBay Motors, sellers
    # tag the "Brand" aspect with the aftermarket PARTS manufacturer
    # (e.g. "Evan Fischer", "TYC") — but buyers search by the vehicle the
    # part fits, not by a generic replacement-parts label. So on Motors,
    # the title/description brand is the vehicle make instead; general
    # eBay keeps the item's real brand, since that's what buyers do
    # search there. The parts manufacturer, if any, still shows up in the
    # Specifications table via desc_specifics — nothing is lost, it just
    # isn't front-loaded into the title.
    motors = getattr(config, "SITE_ID", "US") == "eBayMotors"
    title_brand = _extract_vehicle_make(_clean_title_source(raw_title), desc_specifics) if motors else brand

    # ── Condition (needed before copy generation) ────────────────────
    cond_id    = _resolve_condition(detail)
    if cond_id not in config.VALID_COND:
        cond_id = "1000"
    cond_label = _condition_label(cond_id)

    # ── Title + description copy ─────────────────────────────────────
    # AI-written when a provider key is configured (original, natural copy
    # grounded in the item's real specifics); otherwise — or on any AI
    # failure — the heuristic templated description copy is used.
    #
    # The TITLE is the exception: on eBay Motors the title follows a
    # fixed, locked format (see _compose_motors_title) — an LLM would
    # paraphrase it differently every time, which defeats the point of a
    # locked format, so Motors titles always use the deterministic
    # generator regardless of AI availability. General eBay titles still
    # use AI copy when available, since there's no fixed format to keep.
    ai_copy = ai_writer.generate_listing_copy(
        raw_title, settings.get("keyword", ""), title_brand, desc_specifics, cond_label,
    )
    if motors:
        title = generate_seo_title(raw_title, settings.get("keyword", ""), title_brand, desc_specifics)
    elif ai_copy:
        title = _fit_to_limit(_clean(ai_copy["title"]))
    else:
        title = generate_seo_title(raw_title, settings.get("keyword", ""), title_brand, desc_specifics)

    # ── Seller Item ID (supplier's legacyItemId) ─────────────────────
    seller_item_id = str(
        summary.get("legacyItemId")
        or (detail.get("legacyItemId") if detail else "")
        or summary.get("itemId")
        or (detail.get("itemId") if detail else "")
        or ""
    ).strip()

    # ── Custom Label (our SKU) — {SKU_PREFIX}{legacyItemId} so merge.py works ──
    # legacyItemId is the 12-digit seller item ID e.g. 233514110264
    # Never use part number or short itemId here — it breaks merge.py and dedupe.
    # The prefix is config-driven (output.sku_prefix, default "LJ-"); it was
    # hardcoded to "CPW-" when the tool only served carpartswholesale.
    legacy_id = str(summary.get("legacyItemId") or "").strip()
    if not legacy_id:
        legacy_id = str(detail.get("legacyItemId") or "") .strip() if detail else ""
    if not legacy_id:
        legacy_id = seller_item_id   # last resort fallback
    custom_label = f"{getattr(config, 'SKU_PREFIX', 'LJ-')}{legacy_id}"

    # ── Category ─────────────────────────────────────────────────────
    # Priority (see categories.resolve_category):
    #   1. explicit keyword-map override (user intent)
    #   2. the source eBay item's OWN category id — the most reliable
    #      signal, since eBay already accepted the item under it
    #   3. a title→leaf match against the bundled eBay taxonomy
    #   4. the configured fallback category
    # This fixes the old bug where a configured fallback overrode the
    # item's real category in item-number mode, mis-categorising batches.
    source_cat = ""
    if detail and detail.get("categoryId"):
        source_cat = str(detail["categoryId"]).strip()
    if not source_cat:
        source_cat = str(summary.get("categoryId", "")).strip()
    cat = categories.resolve_category(
        keyword=settings.get("keyword", ""),
        title=title,
        source_category_id=source_cat,
        keyword_map=getattr(config, "KEYWORD_CATEGORY_MAP", {}),
        fallback=getattr(config, "FALLBACK_CATEGORY", ""),
        marketplace=getattr(config, "MARKETPLACE_ID", "EBAY_US"),
    )

    # ── Photos ───────────────────────────────────────────────────────
    pics = _extract_photos(summary, detail)

    # ── Pricing via pricing.py, or a manual override ─────────────────
    source_price = _source_price(summary, detail)

    manual_override = None
    if settings.get("pricing_mode") == "manual":
        manual_prices = settings.get("manual_prices") or {}
        for key in (seller_item_id, legacy_id):
            if key and str(key) in manual_prices:
                try:
                    manual_override = round(max(0.0, float(manual_prices[str(key)])), 2)
                except (TypeError, ValueError):
                    manual_override = None
                break

    if manual_override is not None:
        listing_price = manual_override
        price_source = "manual"
    else:
        price_result = pricing.calculate(source_price, _pricing_config()) if source_price > 0 else None
        if price_result and price_result["viable"]:
            listing_price = price_result["listing_price"]
        else:
            # Fallback: apply the configured multiplier with a $0.99 floor
            mult = max(1.0, float(getattr(config, "PRICE_MULTIPLIER", 2.0)))
            listing_price = max(round(source_price * mult, 2), 0.99) if source_price else 9.99
        price_source = "automatic"

    # ── Description via describe.py ──────────────────────────────────
    html_desc = describe.build_description(
        title     = title,
        brand     = title_brand,
        specifics = desc_specifics,
        condition = cond_label,
        overview  = ai_copy.get("overview") if ai_copy else None,
        bullets   = ai_copy.get("bullets") if ai_copy else None,
        theme     = settings.get("description_theme") or getattr(config, "DESCRIPTION_THEME", None),
        colors    = settings.get("description_colors") or getattr(config, "DESCRIPTION_COLORS", None),
    )

    # ── Assemble row ─────────────────────────────────────────────────
    row = {
        config.ACTION_COL:   "Add",
        "CustomLabel":        custom_label,
        "Category":           cat,
        "Title":              title,
        "Description":        html_desc,
        "Format":             "FixedPriceItem",
        "Duration":           "GTC",
        "StartPrice":         f"{listing_price:.2f}",
        "Quantity":           str(settings.get("quantity", 1)),
        "Location":           settings.get("location", ""),
        "Country":            config.SELLER_COUNTRY,
        "PostalCode":         settings.get("postal", ""),
        "DispatchTimeMax":    str(settings.get("dispatch", 3)),
        "PicURL":             pics,
    }

    # ConditionID — all Motors leaf cats require it
    if cat not in config.NO_CONDITION_CATS:
        row["ConditionID"] = cond_id

    # Shipping & returns (inline mode)
    row["ShippingType"]                     = config.FIXED_SHIPPING_TYPE
    row["ShippingService-1:Option"]         = config.FIXED_SHIPPING_SERVICE
    row["ShippingService-1:Cost"]           = config.FIXED_SHIPPING_COST
    row["ShippingService-1:AdditionalCost"] = config.FIXED_SHIPPING_COST
    row["ShippingService-1:Priority"]       = "1"
    row["ReturnsAcceptedOption"]            = config.FIXED_RETURNS
    if config.FIXED_RETURNS == "ReturnsAccepted":
        row["ReturnsWithinOption"]          = config.FIXED_RETURNS_WITHIN
        row["ShippingCostPaidByOption"]     = config.FIXED_RETURNS_PAID_BY
        row["RefundOption"]                 = config.FIXED_REFUND_OPTION
    else:
        # No returns accepted — eBay expects the follow-on return fields blank.
        row["ReturnsWithinOption"]          = ""
        row["ShippingCostPaidByOption"]     = ""
        row["RefundOption"]                 = ""

    # Item specifics (C: columns)
    row.update(csv_specifics)

    # ── Internal tracking fields (not written to CSV) ─────────────────
    row["_seller_item_id"] = seller_item_id
    row["_source_price"]   = source_price
    row["_listing_price"]  = listing_price
    row["_price_source"]   = price_source
    row["_title"]          = title

    return row


# ═══════════════════════════════════════════════════════════════════
#  PUBLIC: BULK PRICE ADJUSTMENTS  (applied after all rows are built)
# ═══════════════════════════════════════════════════════════════════

def apply_bulk_pricing(rows: list, settings: dict) -> dict:
    """
    Apply batch-wide price adjustments on top of each row's already-computed
    price (automatic formula or manual override). Runs as a distinct pass so
    every adjustment is visible in the price summary before export.

    settings keys (all optional):
        bulk_adjust_pct   float  — e.g. 10 = +10%, -15 = -15%
        round_99          bool   — round each price down to the nearest .99
        min_price         float  — clamp floor
        max_price         float  — clamp ceiling
        locked_items      list[str] — seller item ids excluded from every
                                       adjustment below (manual prices you
                                       don't want touched)

    Returns a summary dict: {"adjusted": int, "locked": int}
    """
    import math

    locked = {str(x) for x in (settings.get("locked_items") or [])}
    pct = settings.get("bulk_adjust_pct")
    try:
        pct = float(pct) if pct is not None else 0.0
    except (TypeError, ValueError):
        pct = 0.0
    round99 = bool(settings.get("round_99"))
    min_p = settings.get("min_price")
    max_p = settings.get("max_price")
    try:
        min_p = float(min_p) if min_p is not None else None
    except (TypeError, ValueError):
        min_p = None
    try:
        max_p = float(max_p) if max_p is not None else None
    except (TypeError, ValueError):
        max_p = None

    adjusted = 0
    locked_count = 0
    for row in rows:
        iid = str(row.get("_seller_item_id") or "")
        if iid and iid in locked:
            locked_count += 1
            continue
        try:
            p = float(row.get("_listing_price", 0))
        except (TypeError, ValueError):
            continue
        original = p
        if pct:
            p = p * (1 + pct / 100)
        if round99:
            p = (math.floor(p) + 0.99) if p >= 1 else 0.99
        if min_p is not None:
            p = max(p, min_p)
        if max_p is not None:
            p = min(p, max_p)
        p = round(max(p, 0.0), 2)
        if p != original:
            adjusted += 1
        row["_listing_price"] = p
        row["StartPrice"] = f"{p:.2f}"

    return {"adjusted": adjusted, "locked": locked_count}


# ═══════════════════════════════════════════════════════════════════
#  PUBLIC: SAVE EBAY UPLOAD CSV
# ═══════════════════════════════════════════════════════════════════

def save_ebay_csv(rows: list, settings: dict) -> str:
    """
    Write the eBay File Exchange upload CSV.

    Format rules (confirmed working in v5):
      - UTF-8 with BOM
      - CRLF line endings
      - Header row UNQUOTED
      - All data cells quoted
      - ConditionID placed after Title, before Description

    Parameters
    ----------
    rows     : list of dicts from build_row()
    settings : settings dict (used for filename slug)

    Returns
    -------
    str : path to the written CSV file
    """
    if not rows:
        print("[build] No rows to write — eBay CSV not created.")
        return ""

    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = _slug(settings.get("keyword") or "items")
    _ensure_dirs()
    path = os.path.join(DIR_UPLOADS, f"ebay_upload_{slug}_{ts}.csv")

    all_cols = ebay_csv_columns(rows)
    data = ebay_csv_bytes(rows, all_cols)

    with open(path, "wb") as f:
        f.write(data)

    print(f"[build] eBay upload CSV → {path}  ({len(rows)} rows)")
    _self_check_ebay(path, rows)
    return path


def ebay_csv_columns(rows: list) -> list[str]:
    """Column order for a set of eBay File Exchange rows — matches v5
    confirmed working format. Shared with the /revise-csv endpoint
    (server.py) so a revise upload uses the exact same column layout as a
    freshly generated one."""
    specific_cols = sorted({
        k for row in rows
        for k in row
        if k.startswith("C:")
    })
    has_cond = any("ConditionID" in row for row in rows)
    cond_col = ["ConditionID"] if has_cond else []
    return (
        config.BASE_COLS[:4]        # ACTION, CustomLabel, Category, Title
        + cond_col                  # ConditionID (before Description)
        + config.BASE_COLS[4:]      # Description, Format, Duration, StartPrice...
        + config.INLINE_SHIP_COLS
        + config.INLINE_RET_COLS
        + specific_cols
    )


def ebay_csv_bytes(rows: list, all_cols: list[str] | None = None) -> bytes:
    """Serialize rows into eBay File Exchange CSV bytes: UTF-8 BOM, CRLF
    line endings, unquoted header, all data cells quoted, ConditionID
    placed after Title/before Description. The one place this format is
    implemented — save_ebay_csv() (new listings) and the /revise-csv
    endpoint (edited listings) both call this instead of each re-encoding
    "what a valid eBay bulk CSV looks like"."""
    if all_cols is None:
        all_cols = ebay_csv_columns(rows)
    BOM = b"\xef\xbb\xbf"
    lines = [BOM + (",".join(all_cols) + "\r\n").encode("utf-8")]
    for row in rows:
        parts = [
            _qv_html(row.get(col, "")) if col == "Description" else _qv(row.get(col, ""))
            for col in all_cols
        ]
        lines.append((",".join(parts) + "\r\n").encode("utf-8"))
    return b"".join(lines)


# ═══════════════════════════════════════════════════════════════════
#  PUBLIC: SAVE SWYFT PRE-LISTING CSV
# ═══════════════════════════════════════════════════════════════════

def save_swyft_csv(rows: list, settings: dict, start_row_num: int = 1) -> str:
    """
    Write the Swyft eBay Prices pre-listing CSV.

    Columns match your C.P.W sheet exactly:
        #  |  SKU  |  STATUS  |  ITEM TITLE  |  Seller Item ID  |  eBay Item #

    eBay Item # is left blank — filled in later by merge.py
    after eBay assigns item numbers on upload confirmation.

    STATUS is set to PENDING (not ACTIVE — listing isn't live yet).

    Parameters
    ----------
    rows           : list of dicts from build_row()
    settings       : settings dict (used for filename slug)
    start_row_num  : row number to start # column from (default 1)
                     Set this to (current_swyft_row_count + 1) so new
                     rows don't conflict with existing row numbers.

    Returns
    -------
    str : path to the written CSV file
    """
    if not rows:
        print("[build] No rows to write — tracking CSV not created.")
        return ""

    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = _slug(settings.get("keyword") or "items")
    _ensure_dirs()
    path = os.path.join(DIR_SWYFT, f"tracking_{slug}_{ts}.csv")

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=config.SWYFT_COLS)
        writer.writeheader()

        for i, row in enumerate(rows, start=start_row_num):
            writer.writerow({
                "#":              i,
                "SKU":            row.get("CustomLabel", ""),
                "STATUS":         "PENDING",
                "ITEM TITLE":     row.get("_title", row.get("Title", "")),
                "Seller Item ID": row.get("_seller_item_id", ""),
                "eBay Item #":    "",   # blank until merge.py fills it in
            })

    print(f"[build] Tracking CSV -> {path}  ({len(rows)} rows)")
    return path


# ═══════════════════════════════════════════════════════════════════
#  PUBLIC: SAVE BOTH CSVs (convenience wrapper)
# ═══════════════════════════════════════════════════════════════════

def save_both(rows: list, settings: dict, start_row_num: int = 1) -> tuple:
    """
    Write both the eBay upload CSV and the Swyft pre-listing CSV.

    Returns
    -------
    tuple[str, str]
        (ebay_csv_path, swyft_csv_path)
        Either path may be empty string if rows was empty.
    """
    ebay_path  = save_ebay_csv(rows, settings)
    swyft_path = save_swyft_csv(rows, settings, start_row_num=start_row_num)
    return ebay_path, swyft_path


# ═══════════════════════════════════════════════════════════════════
#  INTERNAL: SELF-CHECK (mirrors v5 confirmed logic)
# ═══════════════════════════════════════════════════════════════════

def _self_check_ebay(path: str, rows: list):
    """
    Run post-write verification on the eBay upload CSV.
    Prints PASS or lists specific errors found.
    """
    with open(path, "rb") as f:
        raw = f.read()

    # CRLF check
    if b"\r\n" not in raw:
        print("  [SELF-CHECK FAIL] CRLF line endings missing.")
        return

    text  = raw.decode("utf-8-sig")
    vrows = list(csv.DictReader(io.StringIO(text)))
    errors = []

    for i, vrow in enumerate(vrows, 1):
        # Shipping check
        st = vrow.get("ShippingType", "").strip()
        if st != "Flat":
            errors.append(f"Row {i}: ShippingType='{st}' must be Flat → ErrorCode 37")

        fmt = vrow.get("Format", "").strip()
        if fmt != "FixedPriceItem":
            errors.append(f"Row {i}: Format='{fmt}' must be FixedPriceItem")

        # Category check — data-driven via the bundled eBay taxonomy, so a
        # valid leaf (e.g. Fenders 33644) is never flagged as parent/root.
        cat_val = vrow.get("Category", "").strip()
        if not cat_val:
            errors.append(f"Row {i}: Category is empty → ErrorCode 107")
        elif categories.is_parent(cat_val, getattr(config, "MARKETPLACE_ID", "EBAY_US")):
            errors.append(f"Row {i}: Category {cat_val} is a parent/root → ErrorCode 107")

        # ConditionID check
        cond_val = vrow.get("ConditionID", "").strip()
        if not cond_val and cat_val not in config.NO_CONDITION_CATS and cat_val:
            errors.append(f"Row {i}: ConditionID missing → ErrorCode 21916884")
        if cond_val and cat_val in config.NO_CONDITION_CATS:
            errors.append(f"Row {i}: ConditionID present for non-condition cat → Warning 21917121")

        # Price check
        price = vrow.get("StartPrice", "").strip()
        try:
            if float(price) < 0.99:
                errors.append(f"Row {i}: StartPrice={price} is below eBay minimum $0.99")
        except ValueError:
            errors.append(f"Row {i}: StartPrice='{price}' is not a valid number")

        # HTML in specifics check
        for k, v in vrow.items():
            if k.startswith("C:") and ("<" in str(v) or ">" in str(v)):
                errors.append(f"Row {i}: item specific '{k}' contains HTML")

    if errors:
        print(f"\n  [SELF-CHECK] {len(errors)} issue(s) found:")
        for e in errors:
            print(f"    {e}")
    else:
        print(f"  [SELF-CHECK PASS] {len(vrows)} row(s) — no issues found.")
        print(f"  No ErrorCode 107. No ErrorCode 37. No ErrorCode 21916884.")