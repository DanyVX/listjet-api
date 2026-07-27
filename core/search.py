"""
search.py — eBay Browse API: Search + Item Detail Fetcher
===========================================================
Single responsibility: find items from the source seller and return their
full detail records, ready for the next pipeline stage.

Public API
----------
    search_items(settings: dict) -> list[dict]
        Search eBay for items matching settings["keyword"] sold by
        SOURCE_SELLER. Returns a list of item summary dicts (deduplicated).

    fetch_detail(item_id: str) -> dict | None
        Fetch the full Browse API item record for a single legacy item ID.
        Returns None if the item cannot be retrieved after all retries.

    search_and_fetch(settings: dict) -> list[tuple[dict, dict]]
        Convenience wrapper: runs search_items(), then fetch_detail() for
        each result. Returns a list of (summary, detail) pairs where detail
        is not None. Items that return no detail are skipped and counted.

Settings keys consumed
----------------------
    keyword    (str)   — search term, e.g. "fender"
    min_price  (float|None) — lower price bound (None = no limit)
    max_price  (float|None) — upper price bound (None = no limit)
    condition  (str|None)   — "NEW", "USED", or None for any
    max_items  (int)   — maximum listings to return

Dependencies
------------
    config.py  — SOURCE_SELLER, BROWSE_SEARCH_URL, BROWSE_ITEM_URL,
                 MARKETPLACE_ID
    auth.py    — get_token()
    requests   — HTTP client
"""

import re
import time
import random
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import auth
import config


# ── Keyword expansion map ─────────────────────────────────────────────────────
# When the direct keyword pool is exhausted, rotate through related terms so
# the pipeline always has fresh items to process.

_KEYWORD_SYNONYMS: dict = {
    "fender": [
        # direction variants
        "front fender", "rear fender", "left fender", "right fender",
        "driver fender", "passenger fender",
        "driver side fender", "passenger side fender",
        "front left fender", "front right fender",
        "rear left fender", "rear right fender",
        # material / style
        "steel fender", "aluminum fender", "fiberglass fender",
        "primed fender", "painted fender",
        # assembly / panel variants
        "fender panel", "fender assembly", "fender shell",
        "fender replacement", "new fender",
        # body style
        "truck fender", "pickup fender", "suv fender", "van fender",
        "sedan fender", "coupe fender",
    ],

    "bumper": [
        # position
        "front bumper", "rear bumper",
        "front bumper assembly", "rear bumper assembly",
        "front bumper cover", "rear bumper cover",
        # side / style
        "driver bumper", "passenger bumper",
        "steel bumper", "aluminum bumper", "fiberglass bumper",
        "primed bumper", "painted bumper",
        # assembly types
        "bumper cover", "bumper assembly", "bumper reinforcement",
        "bumper valance", "bumper replacement", "new bumper",
        # body style
        "truck bumper", "pickup bumper", "suv bumper", "van bumper",
        "sedan bumper", "coupe bumper",
    ],

    "bumper cover": [
        "front bumper cover", "rear bumper cover",
        "bumper cover set", "bumper cover assembly",
        "primed bumper cover", "painted bumper cover",
        "steel bumper cover", "fiberglass bumper cover",
        "truck bumper cover", "suv bumper cover",
        "driver bumper cover", "passenger bumper cover",
        "bumper cover replacement", "new bumper cover",
    ],

    "hood": [
        # material
        "steel hood", "aluminum hood",
        "fiberglass hood", "carbon hood", "primed hood", "painted hood",
        # assembly types
        "hood panel", "hood assembly", "hood shell",
        "hood replacement", "new hood",
        # body style
        "truck hood", "pickup hood", "suv hood", "van hood",
        "sedan hood", "coupe hood",
    ],

    "door": [
        # position
        "front door", "rear door", "left door", "right door",
        "driver door", "passenger door",
        "driver side door", "passenger side door",
        "front left door", "front right door",
        "rear left door", "rear right door",
        # style
        "2 door", "4 door", "two door", "four door",
        # material / type
        "steel door", "door shell", "door panel",
        "door assembly", "door replacement", "new door",
        # body style
        "truck door", "pickup door", "suv door", "van door",
        "sedan door", "coupe door",
    ],

    "headlight": [
        # position
        "left headlight", "right headlight",
        "driver headlight", "passenger headlight",
        "driver side headlight", "passenger side headlight",
        # assembly types
        "headlight assembly", "headlamp assembly",
        "head light assembly", "headlight set", "headlight pair",
        # style
        "halogen headlight", "led headlight", "hid headlight",
        "projector headlight", "composite headlight",
        "chrome headlight", "black headlight",
        "headlamp", "head lamp",
        # body style
        "truck headlight", "suv headlight", "sedan headlight",
        "headlight replacement", "new headlight",
    ],

    "taillight": [
        # position
        "left taillight", "right taillight",
        "driver taillight", "passenger taillight",
        "driver side taillight", "passenger side taillight",
        # assembly types
        "tail light", "tail lamp", "tail light assembly",
        "taillight assembly", "taillamp assembly",
        "taillight set", "taillight pair",
        # style
        "led taillight", "chrome taillight", "black taillight",
        "smoked taillight", "clear taillight",
        # body style
        "truck taillight", "suv taillight", "sedan taillight",
        "taillight replacement", "new taillight",
    ],

    "grille": [
        # position
        "front grille", "upper grille", "lower grille",
        "center grille",
        # assembly types
        "grille assembly", "grille set",
        "grille replacement", "new grille",
        # style / material
        "chrome grille", "black grille", "billet grille",
        "mesh grille", "honeycomb grille",
        "painted grille", "primed grille",
        # body style
        "truck grille", "pickup grille", "suv grille",
        "sedan grille", "coupe grille",
    ],

    "mirror": [
        # position
        "left mirror", "right mirror",
        "driver mirror", "passenger mirror",
        "driver side mirror", "passenger side mirror",
        # assembly types
        "side mirror", "door mirror",
        "mirror assembly", "mirror set", "mirror pair",
        "mirror replacement", "new mirror",
        # style / features
        "power mirror", "heated mirror", "chrome mirror",
        "black mirror", "painted mirror", "primed mirror",
        "folding mirror", "towing mirror",
        # body style
        "truck mirror", "suv mirror", "van mirror",
    ],

    "brake": [
        # types
        "brake pad", "brake rotor", "brake caliper",
        "brake drum", "brake shoe",
        # position
        "front brake", "rear brake",
        "front brake pad", "rear brake pad",
        "front brake rotor", "rear brake rotor",
        "front brake caliper", "rear brake caliper",
        # sets
        "brake pad set", "brake rotor set", "brake kit",
        # style
        "ceramic brake pad", "semi metallic brake pad",
        "drilled slotted rotor", "vented rotor",
    ],

    "radiator": [
        # assembly types
        "radiator assembly", "radiator set",
        "radiator replacement", "new radiator",
        # material
        "aluminum radiator", "plastic radiator",
        "all aluminum radiator",
        # transmission type
        "automatic radiator", "manual radiator",
        # body style
        "truck radiator", "suv radiator", "van radiator",
        "sedan radiator", "coupe radiator",
    ],

    "quarter panel": [
        # position
        "rear quarter panel", "front quarter panel",
        "left quarter panel", "right quarter panel",
        "driver quarter panel", "passenger quarter panel",
        "driver side quarter panel", "passenger side quarter panel",
        # assembly types
        "quarter panel set", "quarter panel assembly",
        "quarter panel replacement", "new quarter panel",
        # material
        "steel quarter panel", "primed quarter panel",
        # body style
        "truck quarter panel", "suv quarter panel",
        "sedan quarter panel", "coupe quarter panel",
    ],

    "valance": [
        # position
        "front valance", "rear valance",
        "upper valance", "lower valance",
        # assembly types
        "valance panel", "valance assembly",
        "valance replacement", "new valance",
        # style
        "primed valance", "painted valance",
        "truck valance", "suv valance",
    ],

    "spoiler": [
        # position
        "rear spoiler", "trunk spoiler", "roof spoiler",
        "lip spoiler", "front spoiler",
        # assembly types
        "spoiler assembly", "spoiler replacement", "new spoiler",
        # style
        "primed spoiler", "painted spoiler",
        "carbon spoiler", "fiberglass spoiler",
        "truck spoiler", "suv spoiler", "sedan spoiler",
    ],

    "rocker panel": [
        # position
        "left rocker panel", "right rocker panel",
        "driver rocker panel", "passenger rocker panel",
        "driver side rocker panel", "passenger side rocker panel",
        # assembly types
        "rocker panel set", "rocker panel pair",
        "rocker panel assembly", "rocker panel replacement",
        # material
        "steel rocker panel", "primed rocker panel",
        "truck rocker panel", "suv rocker panel",
    ],

    "splash guard": [
        "mud flap", "mud guard", "splash guard set",
        "front mud flap", "rear mud flap",
        "front splash guard", "rear splash guard",
        "mud flap set", "mud flap pair",
        "truck mud flap", "suv mud flap",
    ],
}

# Sub-parts that should never be pulled regardless of keyword match.
# Rule: if the title contains ANY of these words for the given root keyword,
# the item is dropped — it's a sub-part, accessory, or hardware, not the panel itself.
_TITLE_BLOCKLIST: dict = {

    "fender": [
        # inner structure / liners
        "liner", "inner liner", "inner fender", "wheelhouse", "wheel house",
        "wheel arch", "apron", "inner apron",
        # mounting / structural sub-parts
        "bracket", "support", "brace", "extension", "reinforcement", "stay",
        "retainer", "mount", "mounting",
        # body style extras
        "flare", "fender flare", "overfender", "molding", "moulding", "trim",
        "cladding", "lip",
        # hardware
        "bolt", "screw", "clip", "rivet", "nut", "hardware", "fastener",
        # accessories that mount on/near fender
        "mirror", "side mirror", "turn signal", "marker light", "marker lamp",
        "side marker", "splash guard", "mud flap", "mud guard",
        # repair / patch
        "patch", "repair panel", "repair piece", "bed repair", "bed panel",
        # cosmetics
        "emblem", "badge", "decal", "nameplate",
        # covers/guards that aren't the fender itself
        "protector", "cover", "guard", "skirt",
        # other parts that mention fender only as a fitment note
        "headlight", "taillight", "fog light", "fog lamp", "kit",
    ],

    "bumper": [
        # mounting / structural sub-parts
        "bracket", "retainer", "brace", "support", "reinforcement", "absorber",
        "impact bar", "energy absorber", "filler", "filler panel",
        "end cap", "end piece", "corner",
        # hardware
        "bolt", "screw", "clip", "nut", "rivet", "hardware", "fastener",
        "push pin", "push clip",
        # accessories that mount on bumper
        "tow hook", "tow eye", "trailer hitch", "hitch",
        "step pad", "step bar", "running board",
        "license plate", "plate bracket", "plate holder",
        "parking sensor", "sensor", "camera", "fog light", "fog lamp",
        "grille insert", "valance only",
        # cosmetics
        "molding", "moulding", "trim", "strip", "emblem", "badge", "decal",
        # covers (the cover IS a valid listing; sub-pieces of the cover are not)
        "cover clip", "cover retainer", "cover bracket",
    ],

    "bumper cover": [
        "bracket", "retainer", "clip", "bolt", "screw", "hardware",
        "tow hook", "license plate", "sensor", "camera",
        "molding", "trim", "emblem", "badge",
    ],

    "grille": [
        # mounting
        "bracket", "clip", "screw", "bolt", "nut", "hardware", "retainer",
        "mount", "mounting",
        # sub-pieces
        "insert", "mesh", "screen", "surround only", "frame only",
        "inner grille", "upper grille only", "lower grille only",
        # cosmetics / accessories — block standalone cosmetic items, not full assemblies that include them
        "emblem only", "badge only", "logo only", "decal", "nameplate only",
        "trim", "molding", "moulding", "strip",
        # lighting that sits in grille area
        "fog light", "fog lamp", "turn signal", "marker",
    ],

    "valance": [
        # mounting / hardware
        "bracket", "clip", "screw", "bolt", "nut", "hardware", "retainer",
        "brace", "support",
        # cosmetics
        "molding", "moulding", "trim", "strip", "emblem",
        # accessories
        "splash guard", "mud flap", "air dam only", "lip only",
        "sensor", "camera",
    ],

    "engine shield": [
        # hardware
        "bolt", "screw", "clip", "nut", "retainer", "hardware", "fastener",
        # sub-pieces
        "bracket", "support", "brace", "mount",
        # related but different parts (note: "splash shield" kept since engine splash shield is valid)
        "heat shield", "heat blanket",
        "side shield", "transmission shield",
        "trim", "molding",
    ],

    "hood": [
        # hinges / latches / cables
        "hinge", "latch", "release", "cable", "rod", "prop rod", "prop",
        "strut", "lift support", "gas strut",
        # mounting / structure
        "support", "brace", "bracket", "reinforcement", "hinge plate",
        # scoops / vents (accessories, not the hood panel itself)
        "scoop", "vent", "louver",
        # insulation / liner
        "insulation", "liner", "pad", "insulator",
        # cosmetics
        "emblem", "badge", "decal", "nameplate", "molding", "moulding", "trim",
        # hardware
        "bolt", "screw", "clip", "nut", "hardware",
    ],

    "door": [
        # mechanical components
        "hinge", "handle", "lock", "latch", "actuator", "rod",
        "cable", "regulator", "window regulator", "mirror",
        # seals / weatherstrip
        "seal", "weatherstrip", "weather strip", "gasket",
        # glass
        "glass", "window", "vent glass",
        # trim / interior
        "trim", "panel trim", "molding", "moulding", "clip", "screw",
        "speaker", "speaker bracket",
        # hardware
        "bolt", "nut", "hardware", "fastener", "pin",
    ],

    "headlight": [
        # bulbs / electrical
        "bulb", "bulb only", "socket", "harness", "relay", "switch",
        "ballast", "igniter", "led strip", "drl strip",
        # mounting
        "bracket", "clip", "retainer", "mount", "adjuster",
        # hardware
        "screw", "bolt", "nut", "hardware",
        # lenses / covers (sub-piece of the headlight, not the assembly)
        "lens only", "lens cover", "lens", "cover only", "seal", "gasket",
    ],

    "taillight": [
        # bulbs / electrical
        "bulb", "bulb only", "socket", "harness", "relay", "switch",
        "led strip", "circuit board",
        # mounting
        "bracket", "clip", "retainer", "mount",
        # hardware
        "screw", "bolt", "nut", "hardware",
        # lenses / covers
        "lens only", "lens cover", "lens", "cover only", "seal", "gasket",
    ],

    "mirror": [
        # sub-pieces
        "glass only", "glass replacement", "lens only",
        "cover only", "cap only", "housing only",
        # electrical
        "motor", "harness", "switch", "clip", "bracket",
        # hardware
        "bolt", "screw", "nut", "hardware",
    ],

    "radiator": [
        # sub-parts
        "cap", "reservoir", "overflow tank", "coolant tank",
        "fan", "fan blade", "fan clutch", "shroud", "shroud only",
        "hose", "hose clamp", "clamp",
        # mounting / hardware
        "bracket", "mount", "drain", "petcock",
        "bolt", "screw", "nut", "hardware",
    ],

    "quarter panel": [
        # mounting / hardware
        "clip", "bracket", "molding", "moulding", "extension",
        "seal", "weatherstrip", "trim",
        "bolt", "screw", "nut", "hardware",
        # patch / repair
        "patch", "repair section", "repair piece",
    ],

    "spoiler": [
        # mounting / hardware
        "clip", "bracket", "hardware", "bolt", "screw", "nut",
        "retainer", "mount",
        # sub-pieces
        "wing only", "lip only", "end cap", "insert",
        # cosmetics
        "decal", "emblem", "badge", "trim",
    ],

    "rocker panel": [
        # mounting / hardware
        "clip", "bracket", "hardware", "bolt", "screw", "nut",
        # sub-pieces / cosmetics
        "molding only", "moulding only", "trim only", "cover only",
        "extension", "step",
    ],

    "brake": [
        # hardware / lines
        "line", "hose", "clamp", "clip", "hardware", "bleeder",
        "fluid", "grease", "lubricant",
        # controls
        "lever", "pedal", "switch", "sensor", "abs sensor",
        "cable", "adjuster",
    ],
}


_SORT_ORDERS = ["price", "-price", "newlyListed", "endingSoonest"]


def _auto_parts_mode() -> bool:
    """
    True only when the user has explicitly selected the eBay Motors site.

    The synonym and blocklist maps above are pure auto-parts vocabulary,
    but their keys are generic English words. Applied blindly, they poison
    every other niche: a guitar seller searching "fender" would get
    "truck fender"/"primed fender" synonym expansion and lose every title
    containing "guard" (pickguards), "mirror", or "kit"; "door" hits door
    mats, "brake" hits bicycle brakes. The user's site choice is an
    explicit statement of niche, so it gates these filters.
    """
    return getattr(config, "SITE_ID", "US") == "eBayMotors"


def _get_blocked_words(keyword: str) -> list:
    """
    Return the blocklist for a keyword using two-step lookup (only in
    auto-parts mode — see _auto_parts_mode; empty list otherwise):

    1. Exact match  — "headlight assembly" hits its own key if one exists.
    2. Root fallback — if no exact key, find the first blocklist key whose
       word appears as a whole word inside the keyword string.
       e.g. "headlight assembly" -> "headlight" list.
       e.g. "front bumper cover" -> "bumper" list.
       e.g. "grille assembly"    -> "grille" list.
    """
    if not _auto_parts_mode():
        return []

    kw = keyword.strip().lower()

    if kw in _TITLE_BLOCKLIST:
        return _TITLE_BLOCKLIST[kw]

    for root in _TITLE_BLOCKLIST:
        if re.search(rf"\b{re.escape(root)}\b", kw):
            return _TITLE_BLOCKLIST[root]

    return []



def _expand_keywords(keyword: str) -> list:
    """
    Return the list of search queries to send to eBay for a given keyword.

    Index 0 is always the exact keyword — the only query used unless eBay
    runs out of results for it. Synonyms are appended after so search_items
    can fall back to them, but they are never used upfront. The synonym map
    is auto-parts vocabulary, so it only applies in auto-parts mode.
    """
    kw = keyword.strip().lower()
    queries = [keyword]  # exact keyword always first and preferred

    if _auto_parts_mode() and kw in _KEYWORD_SYNONYMS:
        queries.extend(_KEYWORD_SYNONYMS[kw])

    return queries


# ── Retry-enabled session (shared across this module) ────────────────────────
def _make_session() -> requests.Session:
    session = requests.Session()
    # fetch_detail() calls this once per item in a plain sequential loop
    # (core/main.py's fetch_and_build), so whatever this session's worst
    # case is, it's paid by whichever single item happens to hit it — not
    # amortized across the batch. The previous total=6/backoff_factor=2.0
    # backs off 2, 4, 8, 16, 32, 64s between attempts (~126s cumulative
    # worst case) for ONE item that hits a transient 429/503 from eBay.
    # A larger batch has a higher chance of containing at least one such
    # item, so run time didn't scale smoothly with item count — it had a
    # cliff, where one flaky item could single-handedly consume most of
    # the run's entire time budget while every other item finished in
    # under a second. Trimmed so a flaky item still gets retried, but
    # can't blow past a few seconds doing it.
    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[408, 429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


_session: requests.Session = _make_session()


# ── Internal helpers ──────────────────────────────────────────────────────────

def _headers() -> dict:
    """Build standard eBay Browse API request headers."""
    return {
        "Authorization": f"Bearer {auth.get_token()}",
        "X-EBAY-C-MARKETPLACE-ID": config.MARKETPLACE_ID,
    }


def _item_id(item: dict) -> str:
    """Return the most reliable unique ID for an item summary."""
    return str(item.get("legacyItemId") or item.get("itemId") or "")


def _build_filters(settings: dict) -> list[str]:
    """
    Build the eBay filter string segments from settings.

    eBay Browse API filter format:
        sellers:{<sellerName>}
        price:[lo..hi],priceCurrency:USD
        conditions:{NEW}  or  conditions:{USED}
    """
    filters = [f"sellers:{{{config.SOURCE_SELLER}}}"]

    lo = settings.get("min_price")
    hi = settings.get("max_price")
    if lo or hi:
        lo_val = lo if lo is not None else 0
        hi_val = hi if hi is not None else 999_999
        filters.append(f"price:[{lo_val}..{hi_val}],priceCurrency:{getattr(config, 'CURRENCY', 'USD')}")

    condition = settings.get("condition")
    if condition == "NEW":
        filters.append("conditions:{NEW}")
    elif condition == "USED":
        filters.append("conditions:{USED}")

    return filters


# ── Public: search ────────────────────────────────────────────────────────────

def _fetch_page(query: str, filters: list, offset: int, limit: int,
                sort_order: str = None) -> tuple:
    """
    Fetch a single page of search results. Returns (items_list, total_count).
    Returns ([], 0) on any error.
    """
    params = {
        "q":      query,
        "filter": ",".join(filters),
        "limit":  limit,
        "offset": offset,
    }
    if sort_order:
        params["sort"] = sort_order

    try:
        response = _session.get(
            config.BROWSE_SEARCH_URL,
            headers=_headers(),
            params=params,
            timeout=20,
        )
    except requests.exceptions.RequestException as exc:
        print(f"[search] Network error (q='{query}' offset={offset}): {exc}")
        return [], 0

    if response.status_code != 200:
        print(
            f"[search] HTTP {response.status_code} (q='{query}' offset={offset}). "
            f"Response: {response.text[:200]}"
        )
        return [], 0

    data = response.json()
    return data.get("itemSummaries", []), int(data.get("total", 0))


def search_items(settings: dict) -> list:
    """
    Search eBay Browse API for items matching settings["keyword"].

    Multi-query strategy to avoid exhaustion
    ----------------------------------------
    Instead of only searching the exact keyword, this function expands the
    keyword into a list of related queries (synonyms, sub-types, variants).
    For each query it pages through ALL available offsets and rotates through
    multiple sort orders (price, -price, newlyListed, endingSoonest).

    This means a keyword like "fender" will also pull "fender liner",
    "fender flare", "inner fender", etc. — vastly increasing the pool of
    fresh items even after many runs on the same keyword.

    Items are title-filtered to contain at least one query word, and
    deduplicated by item ID across all queries before returning.

    Parameters
    ----------
    settings : dict
        Must contain: keyword, max_items.
        Optional:     min_price, max_price, condition.

    Returns
    -------
    list[dict]
        Up to settings["max_items"] deduplicated item summary dicts.
    """
    keyword      = settings["keyword"].strip()
    root_kw      = keyword.lower()           # used for blocklist lookup throughout
    max_items    = int(settings.get("max_items", 50))
    filters      = _build_filters(settings)

    # Index 0 = exact keyword. Synonyms only used if eBay exhausts exact results.
    queries = _expand_keywords(keyword)
    print(f"\n[search] Keyword '{keyword}' — exact query first, "
          f"{len(queries) - 1} fallback synonym(s) available.")

    seen_ids:   set  = set()
    all_unique: list = []

    for q_index, query in enumerate(queries):
        if len(all_unique) >= max_items:
            break

        is_fallback = q_index > 0
        if is_fallback:
            print(f"\n[search] Exact keyword exhausted — trying fallback synonym: '{query}'")
        else:
            print(f"\n[search] --- Exact query: '{query}' ---")

        # Title filter uses the QUERY words (so "front fender" requires both words).
        # Blocklist always uses the ROOT keyword so fender blocklist applies even
        # when querying "front fender" as a fallback synonym.
        query_words   = [w for w in query.lower().split() if len(w) > 2]
        blocked_words = _get_blocked_words(root_kw)

        ebay_exhausted_for_query = False

        for sort_order in _SORT_ORDERS:
            if len(all_unique) >= max_items:
                break

            offset = 0

            while len(all_unique) < max_items:
                limit = min(50, max_items - len(all_unique) + 50)
                page_items, total = _fetch_page(query, filters, offset, limit, sort_order)

                if not page_items:
                    print(f"[search] No more results from eBay (sort={sort_order} offset={offset}).")
                    ebay_exhausted_for_query = True
                    break

                # Title-filter: ALL query words must appear as whole words in the title.
                if query_words:
                    filtered = []
                    for item in page_items:
                        title_lower = (item.get("title") or "").lower()
                        if all(re.search(rf"\b{re.escape(w)}\b", title_lower) for w in query_words):
                            filtered.append(item)
                else:
                    filtered = page_items

                # Blocklist filter: always keyed off the ROOT keyword, not the synonym.
                if blocked_words:
                    filtered = [
                        item for item in filtered
                        if not any(b in (item.get("title") or "").lower() for b in blocked_words)
                    ]

                # Deduplicate globally across all queries
                new_items = []
                for item in filtered:
                    iid = _item_id(item)
                    if iid and iid not in seen_ids:
                        seen_ids.add(iid)
                        new_items.append(item)

                if new_items:
                    all_unique.extend(new_items)
                    print(
                        f"[search] +{len(new_items)} new | sort={sort_order} "
                        f"offset={offset} | total new: {len(all_unique)}/{max_items}"
                    )
                else:
                    print(
                        f"[search] Page all seen | sort={sort_order} "
                        f"offset={offset} — continuing to next page..."
                    )

                offset += limit

                if offset >= total:
                    print(f"[search] Reached end of eBay results for '{query}' sort={sort_order}.")
                    ebay_exhausted_for_query = True
                    break

                time.sleep(0.4)

        time.sleep(0.5)

        # Only move to synonyms if the exact keyword is truly exhausted
        if not ebay_exhausted_for_query and q_index == 0:
            print(f"[search] Exact keyword '{keyword}' hit max_items — no synonyms needed.")
            break

    result = all_unique[:max_items]

    if len(result) < max_items:
        print(
            f"\n[search] ⚠️  Only {len(result)} new item(s) found — "
            f"eBay has no more unseen results for '{keyword}' across all query variants."
        )
    else:
        print(f"\n[search] ✅ {len(result)} item(s) found — target of {max_items} reached.\n")

    return result


# ── Public: fetch single item detail ─────────────────────────────────────────

def fetch_detail(item_id: str) -> Optional[dict]:
    """
    Fetch the full Browse API item record for a legacy item ID.

    eBay Browse API accepts the item ID in several formats. We try three
    variants in order and return the first successful response that includes
    a categoryId (required for listing). Returns None if all attempts fail.

    Parameters
    ----------
    item_id : str
        The legacyItemId (preferred) or itemId from a search summary.

    Returns
    -------
    dict | None
        Full item detail dict, or None if the item could not be fetched.
    """
    item_id = str(item_id).strip()
    if not item_id:
        return None

    formats = [
        f"v1|{item_id}|0",
        item_id,
        f"v1|{item_id}|",
    ]

    for fmt in formats:
        try:
            response = _session.get(
                config.BROWSE_ITEM_URL.format(fmt),
                headers=_headers(),
                timeout=20,
            )
        except requests.exceptions.RequestException:
            time.sleep(0.3)
            continue

        if response.status_code == 200:
            data = response.json()
            if data.get("categoryId"):
                return data

        time.sleep(0.3)

    return None


# ── Public: search + fetch (convenience) ─────────────────────────────────────

def search_and_fetch(settings: dict) -> list:
    """
    Run a full search and fetch details for every result.

    Calls search_items() then fetch_detail() for each summary.
    Items where fetch_detail() returns None are skipped.

    Parameters
    ----------
    settings : dict
        Passed directly to search_items().

    Returns
    -------
    list[tuple[dict, dict]]
        List of (summary, detail) pairs. Both elements are guaranteed
        non-None and detail is guaranteed to have a categoryId.
    """
    summaries = search_items(settings)
    if not summaries:
        print("[search] No summaries returned — nothing to fetch.")
        return []

    print(f"[search] Fetching details for {len(summaries)} item(s)...")
    pairs:   list = []
    skipped: int  = 0

    for summary in summaries:
        iid    = _item_id(summary)
        detail = fetch_detail(iid)

        if detail is None:
            print(f"[search] SKIP item {iid} — no detail/categoryId returned.")
            skipped += 1
            continue

        pairs.append((summary, detail))
        time.sleep(0.3)

    if skipped:
        print(f"[search] {skipped} item(s) skipped (no detail).")

    print(f"[search] {len(pairs)} (summary, detail) pair(s) ready.\n")
    return pairs