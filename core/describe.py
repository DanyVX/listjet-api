"""
describe.py — Listing description generator
===============================================================
Generates a clean, light, single-column eBay listing description:
  - Slim accent bar + left-aligned title, no dark gradient banner
  - Condition / brand / position shown as small pill "fact chips"
  - Overview (left) + Specifications table (right)
  - "What's Included" — two-column checklist (no card grid)
  - Compatibility & Interchange — bordered fact box
  - Key Points — numbered list (no dark highlight block)
  - Minimal footer strip

Only inline styles and basic tags are used (div/table/p/span/strong),
matching what eBay's listing description field actually renders — no
external CSS, JS, iframes, or forms.

USAGE
-----
  from describe import build_description

  html = build_description(
      title       = "2006-2007 Honda Accord Bumper Cover Front Primed",
      brand       = "Honda",
      specifics   = {"Fitment Type": "Direct Replacement", "Material": "Plastic", "Model Number": "HO1100233C"},
      condition   = "New",
      position    = None,   # e.g. "Rear" — optional, shown as a fact chip if present
  )
"""

import re

try:
    import config as _config
except ImportError:
    # describe.py is importable standalone (docs example usage) — treat
    # that as general-eBay mode.
    _config = None


def _auto_parts_mode() -> bool:
    """Fitment/compatibility extraction is automotive-only vocabulary —
    it's gated on the user's explicit eBay Motors site selection, same as
    the search filters (see search._auto_parts_mode)."""
    return getattr(_config, "SITE_ID", "US") == "eBayMotors"


# ═══════════════════════════════════════════════════════════════════
#  DESCRIPTION THEMES
#  Every colour in the template comes from a palette so sellers can pick
#  a preset (dark is the default — the old light theme had visibility
#  problems) or supply their own accent/background/text colours.
# ═══════════════════════════════════════════════════════════════════

DEFAULT_THEME = "dark"

THEMES: dict[str, dict] = {
    # High-contrast dark card — the new default. Reads clearly on eBay's
    # white item page instead of washing out like the old light theme.
    "dark": {
        "card_bg": "#0f172a", "card_border": "#1e293b",
        "heading": "#f8fafc", "text": "#cbd5e1", "body": "#cbd5e1",
        "muted": "#94a3b8", "hairline": "#1e293b", "hairline2": "#233043",
        "accent": "#2dd4bf", "accent2": "#14b8a6",
        "chip_bg": "#1e293b", "chip_border": "#334155", "chip_text": "#e2e8f0",
        "check_bg": "#134e4a", "panel_bg": "#1e293b", "panel_border": "#334155",
        "cond_used": "#fbbf24", "cond_refurb": "#38bdf8",
    },
    # The original light card, kept for sellers who prefer it.
    "light": {
        "card_bg": "#ffffff", "card_border": "#e2e8f0",
        "heading": "#0f172a", "text": "#334155", "body": "#475569",
        "muted": "#94a3b8", "hairline": "#edf1f5", "hairline2": "#f1f5f9",
        "accent": "#0f766e", "accent2": "#14b8a6",
        "chip_bg": "#f8fafc", "chip_border": "#dde3ea", "chip_text": "#334155",
        "check_bg": "#ecfdf5", "panel_bg": "#f8fafc", "panel_border": "#edf1f5",
        "cond_used": "#b45309", "cond_refurb": "#0e7490",
    },
    # A softer, warmer dark — good middle ground / high contrast neutral.
    "slate": {
        "card_bg": "#1e293b", "card_border": "#334155",
        "heading": "#f8fafc", "text": "#e2e8f0", "body": "#cbd5e1",
        "muted": "#a8b3c4", "hairline": "#334155", "hairline2": "#3b4a61",
        "accent": "#38bdf8", "accent2": "#0ea5e9",
        "chip_bg": "#0f172a", "chip_border": "#475569", "chip_text": "#e2e8f0",
        "check_bg": "#0c4a6e", "panel_bg": "#0f172a", "panel_border": "#475569",
        "cond_used": "#fbbf24", "cond_refurb": "#7dd3fc",
    },
}

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _is_dark(hex_color: str) -> bool:
    """Rough perceived-luminance test so custom colours pick sane defaults."""
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return True
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) < 140


def _safe_hex(value, fallback: str) -> str:
    v = str(value or "").strip()
    return v if _HEX_RE.match(v) else fallback


def resolve_palette(theme: str | None = None, colors: dict | None = None) -> dict:
    """
    Return a full colour palette for build_description().

    theme  : one of THEMES ("dark" default, "light", "slate").
    colors : optional custom overrides — any of {background, text, accent}.
             Start from the preset that matches the chosen darkness so the
             derived greys/borders stay coherent, then apply the overrides.
    """
    base = dict(THEMES.get((theme or DEFAULT_THEME).lower(), THEMES[DEFAULT_THEME]))
    colors = colors or {}
    bg = colors.get("background")
    text = colors.get("text")
    accent = colors.get("accent")

    if bg:
        bg = _safe_hex(bg, base["card_bg"])
        # Re-base off dark or light so chips/panels/hairlines read correctly.
        base = dict(THEMES["dark"] if _is_dark(bg) else THEMES["light"])
        base["card_bg"] = bg
    if text:
        t = _safe_hex(text, base["text"])
        base["text"] = base["body"] = base["heading"] = t
    if accent:
        a = _safe_hex(accent, base["accent"])
        base["accent"] = base["accent2"] = a

    return base


# ═══════════════════════════════════════════════════════════════════
#  PART-TYPE KNOWLEDGE BASE
#  Maps keyword fragments → (overview paragraph, 3 feature cards, bullet highlights)
#  Add more part types here as you expand your inventory.
# ═══════════════════════════════════════════════════════════════════

_PART_PROFILES = {
    "bumper": {
        "overview": (
            "Restore your vehicle's exterior with this direct replacement bumper cover. "
            "Engineered to match OEM dimensions and mounting points exactly, it installs "
            "without modification and accepts factory paint codes. The high-impact plastic "
            "construction provides excellent resistance to minor impacts and everyday wear."
        ),
        "cards": [
            ("🛠️", "Direct Fit",         "Matches factory mounting points exactly — no drilling, no trimming, no hassle."),
            ("⚙️", "OEM-Grade Plastic",   "High-impact plastic construction engineered to absorb minor impacts and resist cracking."),
            ("✅", "Paint Ready",          "Primed surface accepts all factory and aftermarket paint codes straight out of the box."),
        ],
        "bullets": [
            ("Exact OEM Dimensions", "Engineered to match factory specs for a seamless, gap-free fit."),
            ("High-Impact Plastic",  "Durable material that holds up to everyday road use."),
            ("No Drilling Required", "Direct bolt-on replacement — installs with existing hardware."),
            ("Primed Finish",        "Ready for paint — saves time and prep work."),
            ("Quality Inspected",    "Every unit checked before shipping to ensure fitment accuracy."),
        ],
    },
    "fender": {
        "overview": (
            "Return your vehicle's body to factory condition with this direct replacement fender. "
            "Constructed from durable steel or high-strength plastic to match the original equipment "
            "profile. Mounting holes are pre-drilled to align perfectly with existing bolt locations, "
            "making installation straightforward for any technician or DIY enthusiast."
        ),
        "cards": [
            ("🛠️", "Bolt-On Replacement", "Pre-drilled mounting holes align with factory bolt locations for a clean install."),
            ("⚙️", "OEM Profile Match",   "Contoured to match the exact body lines of the original fender."),
            ("✅", "Paint Ready",          "Primed and ready to accept factory or custom paint codes."),
        ],
        "bullets": [
            ("Factory Profile",         "Contoured body lines match the OEM fender precisely."),
            ("Pre-Drilled Holes",       "No modification needed — mounts with existing hardware."),
            ("Durable Construction",    "Built to withstand road debris and everyday driving conditions."),
            ("Primed Finish",           "Smooth surface ready for painting to your vehicle's colour."),
            ("Direct OEM Replacement",  "Restores factory appearance and structural integrity."),
        ],
    },
    "hood": {
        "overview": (
            "Restore your vehicle's front end with this direct replacement hood. Formed to match "
            "OEM panel dimensions and body contours exactly, it provides a flush fit with factory "
            "gaps. Constructed from durable steel for strength and long-term resistance to warping. "
            "Hinges and latch hardware from your original hood transfer directly."
        ),
        "cards": [
            ("🛠️", "Precise Panel Fit",  "Formed to OEM dimensions for flush gaps and clean body lines."),
            ("⚙️", "Steel Construction", "Full steel panel delivers the structural strength of the factory hood."),
            ("✅", "Hardware Transfer",   "Existing hinges, struts, and latch hardware bolt straight on."),
        ],
        "bullets": [
            ("OEM Panel Dimensions",    "Matches factory gaps on all four edges for a professional finish."),
            ("Full Steel Construction", "Resists warping and denting better than aftermarket composites."),
            ("Direct Hardware Reuse",   "Hinges and latch bolt to existing locations without modification."),
            ("Primed Finish",           "Smooth surface ready for your vehicle's factory colour."),
            ("Quality Checked",         "Panel flatness and mounting holes verified before shipping."),
        ],
    },
    "grille": {
        "overview": (
            "Refresh your vehicle's front fascia with this direct replacement grille assembly. "
            "Designed to snap or bolt into the factory location with no modification, it restores "
            "the original look and maintains proper airflow to the radiator and cooling system. "
            "Finished in factory-matched styling."
        ),
        "cards": [
            ("🛠️", "Direct Snap-In Fit",  "Clips or bolts into factory location with zero modification required."),
            ("⚙️", "Airflow Maintained",   "Opening pattern matches OEM to preserve radiator cooling performance."),
            ("✅", "Factory Styling",       "Contoured to restore the original front fascia appearance."),
        ],
        "bullets": [
            ("No Modification Needed",  "Direct clip-in or bolt-on replacement."),
            ("Cooling Performance",     "Maintains factory airflow to the radiator."),
            ("OEM Appearance",          "Restores the original front-end look of your vehicle."),
            ("Durable Build",           "UV-resistant finish to prevent fading over time."),
            ("Quality Inspected",       "Fitment and finish verified before shipping."),
        ],
    },
    "headlight": {
        "overview": (
            "Restore full forward visibility with this direct replacement headlight assembly. "
            "The unit is a complete drop-in replacement — housing, lens, and reflector included. "
            "Wiring connectors match the factory plug exactly, so installation requires no splicing "
            "or adapters. DOT and SAE compliant for road-legal use."
        ),
        "cards": [
            ("🛠️", "Plug-and-Play",       "Factory wiring connector matches exactly — no splicing, no adapters needed."),
            ("⚙️", "Complete Assembly",    "Housing, lens, and reflector included — everything needed to restore full lighting."),
            ("✅", "DOT / SAE Compliant",  "Meets all federal road-lighting standards for legal on-road use."),
        ],
        "bullets": [
            ("Factory Connector Match",  "Plugs directly into existing wiring — zero modification."),
            ("Complete Assembly",        "No separate parts to source — everything is included."),
            ("DOT & SAE Approved",       "Meets federal lighting standards for safe, legal road use."),
            ("Clear Polycarbonate Lens", "UV-coated lens resists yellowing and hazing over time."),
            ("Quality Inspected",        "Electrical function and lens clarity verified before shipping."),
        ],
    },
    "tail light": {
        "overview": (
            "Restore your vehicle's rear lighting with this direct replacement tail light assembly. "
            "A complete unit — housing, lens, and bulb sockets included. Wiring harness connector "
            "matches the factory plug exactly for a simple, splice-free install. DOT and SAE "
            "compliant for safe, road-legal operation."
        ),
        "cards": [
            ("🛠️", "Plug-and-Play",       "Factory harness connector matches directly — no splicing required."),
            ("⚙️", "Complete Assembly",    "Housing, lens, and sockets all included in one ready-to-install unit."),
            ("✅", "DOT / SAE Compliant",  "Meets all federal standards for rear lighting and road legality."),
        ],
        "bullets": [
            ("Factory Plug Match",        "Direct wiring connection with zero modification."),
            ("Complete Assembly",         "No additional parts needed — full unit ready to install."),
            ("DOT & SAE Certified",       "Complies with all rear lighting road standards."),
            ("Durable Lens",              "UV-treated lens material resists cracking and discolouration."),
            ("Quality Inspected",         "Electrical function verified before shipping."),
        ],
    },
    "mirror": {
        "overview": (
            "Restore full side visibility with this direct replacement side view mirror. "
            "Designed as an exact OEM fit — mounting points, glass angle, and housing contour "
            "all match the factory unit. Available with manual or power-fold function to match "
            "your vehicle's original specification."
        ),
        "cards": [
            ("🛠️", "OEM Mount Match",    "Mounting holes and bracket align with factory locations exactly."),
            ("⚙️", "Factory Glass Angle", "Mirror glass matches OEM viewing angle straight out of the box."),
            ("✅", "Function Matched",     "Manual or power-fold version matched to your vehicle's original spec."),
        ],
        "bullets": [
            ("Direct Bolt-On",           "Factory mounting points align without modification."),
            ("OEM Glass Angle",          "Viewing angle matched to original equipment specification."),
            ("Correct Function",         "Power or manual operation matches factory configuration."),
            ("Durable Housing",          "UV-resistant plastic housing maintains colour and finish."),
            ("Quality Inspected",        "Glass clarity and mounting fitment checked before shipping."),
        ],
    },
    "brake pad": {
        "overview": (
            "Restore confident, reliable stopping power with these direct replacement brake pads. "
            "Engineered to meet or exceed OEM stopping performance, they are formulated to minimise "
            "dust and noise while delivering consistent pedal feel across all temperature ranges. "
            "Direct fit — no modification to calipers or brackets required."
        ),
        "cards": [
            ("🛠️", "Direct OEM Fit",      "No caliper or bracket modification needed — installs straight onto factory hardware."),
            ("⚙️", "Low Dust Formula",     "Advanced friction material keeps wheels cleaner compared to standard pads."),
            ("✅", "Quiet Operation",       "Chamfered and slotted design eliminates brake squeal under normal conditions."),
        ],
        "bullets": [
            ("OEM or Better Stopping",   "Friction formula meets or exceeds factory braking performance."),
            ("Low Dust",                 "Keeps wheels cleaner with reduced brake dust output."),
            ("Noise-Free Design",        "Chamfered edges and slots eliminate squeal under normal use."),
            ("Consistent Pedal Feel",    "Stable friction coefficient from cold stop to high-heat use."),
            ("Direct Replacement",       "Bolts onto factory calipers and brackets without modification."),
        ],
    },
    "rotor": {
        "overview": (
            "Restore factory braking performance with this direct replacement brake rotor. "
            "Machined to OEM dimensional tolerances for true, wobble-free rotation. "
            "The vented or solid design matches your vehicle's original specification to maintain "
            "correct heat dissipation and brake bias."
        ),
        "cards": [
            ("🛠️", "OEM Dimensional Match", "Machined to factory tolerances — direct hub mount, no shimming required."),
            ("⚙️", "True-Running Surface",   "Precision ground braking surface eliminates pedal pulsation."),
            ("✅", "Correct Venting",         "Vented or solid design matched to factory specification for proper heat management."),
        ],
        "bullets": [
            ("Factory Tolerance Machining", "Meets OEM specs for runout and thickness variation."),
            ("Pulsation-Free",              "Precision ground surface eliminates brake pedal vibration."),
            ("Matched Venting",             "Correct vented or solid design maintains factory heat dissipation."),
            ("Direct Hub Fit",              "Bolt pattern and hub bore match factory dimensions exactly."),
            ("Quality Inspected",           "Dimensional check performed on every unit before shipping."),
        ],
    },
    "alternator": {
        "overview": (
            "Restore reliable electrical output with this direct replacement alternator. "
            "Remanufactured or new unit tested to meet or exceed OEM output specifications at "
            "all RPM ranges. Plug connector and mounting bracket match the factory unit exactly "
            "for a straightforward swap."
        ),
        "cards": [
            ("🛠️", "Direct Plug-In",       "Factory wiring connector and mounting bracket match exactly — no adapters."),
            ("⚙️", "OEM Output Matched",    "Tested to deliver correct amperage output across the full RPM range."),
            ("✅", "Load Tested",            "Every unit bench-tested under full electrical load before leaving the warehouse."),
        ],
        "bullets": [
            ("Factory Connector Match",  "Plugs directly into existing wiring with no modification."),
            ("Full Output Tested",       "Bench-tested at rated amperage under load before shipping."),
            ("OEM Bracket Alignment",    "Mounting points match factory locations exactly."),
            ("Internal Regulator",       "Integrated voltage regulator maintains stable charging voltage."),
            ("Quality Inspected",        "Electrical performance verified on every unit."),
        ],
    },
    "hvac": {
        "overview": (
            "Restore your vehicle's climate control system with this direct replacement HVAC part. "
            "Designed to fit and function exactly like the original equipment component on specified "
            "vehicles. Features durable construction and has undergone strict on-vehicle testing to "
            "guarantee proper fitment and performance, providing OE quality at an excellent value."
        ),
        "cards": [
            ("🛠️", "Direct Replacement",  "Fits and functions exactly like the original equipment part for a hassle-free repair."),
            ("⚙️", "Quality Construction", "Built with durable materials to ensure long-lasting climate control operation."),
            ("✅", "Vehicle Tested",        "Undergone rigorous on-vehicle testing to ensure proper fit and performance."),
        ],
        "bullets": [
            ("Climate Control Restored",  "Fixes malfunctioning HVAC components reliably."),
            ("Excellent Value",           "Provides Original Equipment (OE) quality at a lower price point."),
            ("Direct Match",              "Engineered to match the dimensions and mounting points of the factory part."),
            ("Durable Build",             "Quality materials ensure reliable long-term operation."),
            ("Quality Assured",           "Proven performance through strict physical vehicle testing."),
        ],
    },
    "strut": {
        "overview": (
            "Restore ride quality and handling with this direct replacement strut or shock absorber. "
            "Engineered to OEM ride and damping specifications, it returns your vehicle's suspension "
            "geometry and handling balance to factory condition. Installs on factory mounts without "
            "modification."
        ),
        "cards": [
            ("🛠️", "OEM Mount Fit",       "Installs directly onto factory upper and lower mounts — no modification required."),
            ("⚙️", "OEM Damping Tuned",    "Valving engineered to restore factory ride quality and handling balance."),
            ("✅", "Geometry Maintained",   "Correct ride height and suspension geometry preserved after installation."),
        ],
        "bullets": [
            ("Factory Mount Fit",        "Direct bolt-on to existing upper and lower mount locations."),
            ("OEM Ride Quality",         "Damping valving matched to factory specification."),
            ("Handling Restored",        "Correct suspension geometry and handling balance maintained."),
            ("Durable Seals",            "Quality oil seals prevent leaks over the full service life."),
            ("Quality Inspected",        "Damping function verified before shipping."),
        ],
    },
    "exhaust": {
        "overview": (
            "Restore factory exhaust flow and sound with this direct replacement exhaust component. "
            "Manufactured from aluminised or stainless steel to resist corrosion and heat. "
            "Pipe diameters and flange patterns match OEM specifications for a leak-free, "
            "weld-free installation."
        ),
        "cards": [
            ("🛠️", "OEM Flange Match",    "Flange pattern and pipe diameter match factory specs — no welding required."),
            ("⚙️", "Corrosion Resistant",  "Aluminised or stainless steel construction resists rust and heat damage."),
            ("✅", "Leak-Free Fit",         "Precision-formed joints seat cleanly against factory flanges."),
        ],
        "bullets": [
            ("OEM Pipe Diameter",         "Maintains factory exhaust flow and backpressure."),
            ("Bolt-On Installation",      "No welding — factory flanges and hangers align exactly."),
            ("Corrosion Resistant",       "Aluminised or stainless construction extends service life."),
            ("Leak-Free Joints",          "Precision-formed flanges seat cleanly for zero exhaust leaks."),
            ("Quality Inspected",         "Weld integrity and fitment verified before shipping."),
        ],
    },
}

# Default profile used when no keyword match is found. The keyed profiles
# above are all automotive because that's the launch niche's vocabulary —
# but the tool works against ANY eBay seller now, so the fallback must not
# mention vehicles, OEM fitment, or installation: it has to read naturally
# under a phone case, a yoga mat, or a bumper cover alike.
_DEFAULT_PROFILE = {
    "overview": (
        "A quality product, carefully sourced and checked before listing. "
        "Exactly what's shown in the photos and described in the specifications — "
        "reviewed for accuracy so what arrives matches what you ordered. "
        "Packed securely and shipped promptly after payment."
    ),
    "cards": [
        ("🛠️", "As Described",       "Photos and specifications reviewed for accuracy before listing."),
        ("⚙️", "Quality Sourced",     "Selected from reliable stock and checked before dispatch."),
        ("✅", "Fast Dispatch",        "Packed securely and shipped promptly after payment clears."),
    ],
    "bullets": [
        ("Accurate Listing",        "The item you receive matches the photos and specifications shown."),
        ("Checked Before Shipping", "Condition and completeness verified before dispatch."),
        ("Secure Packaging",        "Packed to arrive in the condition described."),
        ("Prompt Handling",         "Orders ship within the stated handling time."),
        ("Buyer Support",           "Questions answered quickly — message any time before or after purchase."),
    ],
}


# ═══════════════════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════════════════

def _get_profile(title: str) -> dict:
    """Return the best matching part profile for the given title."""
    t = title.lower()
    for keyword, profile in _PART_PROFILES.items():
        if keyword in t:
            return profile
    return _DEFAULT_PROFILE


_COMPAT_MODEL_STOP_WORDS = (
    "primed|painted|capa|new|oem|front|rear|left|right|sedan|coupe|suv|"
    "truck|van|pickup|driver|passenger|pair|chrome|black|textured|"
    "unpainted|bumper|fender|hood|grille|headlight|headlamp|taillight|"
    "tail|mirror|door|panel|cover|assembly|quarter|valance|spoiler|"
    "rocker|radiator|brake|pad|rotor|strut|exhaust|alternator|splash|"
    "guard|kit|bracket|liner"
)


def _extract_compatibility(title: str, brand: str, specifics: dict) -> str:
    """
    Build the compatibility line shown under the listing title.
    Tries to extract year range and model from the title first,
    then falls back to brand + specifics.

    Returns "" outside auto-parts mode: the model-guessing heuristic below
    assumes vehicle titles ("2006-2007 Honda Accord ...") and misfires on
    generic products — e.g. brand "Anker" followed by product words would
    read as a vehicle model and produce "Fits: Anker Wireless Charger".
    """
    if not _auto_parts_mode():
        return ""
    # Try to pull year range from title e.g. "2006-2007 Honda Accord"
    year_match = re.search(r"((?:19|20)\d{2})\s*[-–]\s*((?:19|20)\d{2})", title)
    year_str   = f"{year_match.group(1)}-{year_match.group(2)}" if year_match else ""

    # Try to pull model name — word(s) after brand in title, stopping at
    # the first position/attribute/part-type word so we don't swallow the
    # part type itself (e.g. "Honda Accord Bumper Cover" -> model="Accord",
    # not "Accord Bumper Cover").
    model_str = ""
    if brand:
        m = re.search(
            rf"{re.escape(brand)}\s+([\w\s-]+?)(?:\s+(?:{_COMPAT_MODEL_STOP_WORDS})\b|$)",
            title, re.IGNORECASE,
        )
        if m:
            model_str = m.group(1).strip()

    # Build compatibility string
    parts = []
    if year_str:
        parts.append(year_str)
    if brand:
        parts.append(brand)
    if model_str:
        parts.append(model_str)

    # A compatibility line only means something when actual fitment data
    # was extracted (a year range or a model). Brand alone is not fitment —
    # "Fits: Anker" under a wireless charger is nonsense — so return ""
    # and let the caller omit the line entirely.
    compat = " ".join(parts) if (year_str or model_str) else ""

    # Add any fitment-related specifics
    fitment_keys = ["Fitment Type", "fitment type", "Placement on Vehicle", "placement on vehicle"]
    for k in fitment_keys:
        v = specifics.get(k, "")
        if compat and v and "specific" in v.lower():
            compat += " (Specific fitment — please verify your model)"
            break

    return compat


def _build_tech_table_v2(specifics: dict, pal: dict) -> str:
    """Build the Specifications table rows from item specifics."""
    # Priority keys to show first, in this order
    priority = [
        "Fitment Type", "Type", "Material", "Model Number",
        "Placement on Vehicle", "Position", "Surface Finish",
        "Warranty", "OE/OEM Part Number", "Manufacturer Part Number",
    ]

    rows_html = ""
    shown     = set()

    def _row(label, value, last=False):
        border = "" if last else f"border-bottom: 1px solid {pal['hairline2']};"
        return (
            f'<tr style="{border}">'
            f'<td style="padding: 7px 0; color:{pal["muted"]};">{label}</td>'
            f'<td style="padding: 7px 0; text-align: right; color:{pal["heading"]}; font-weight:600;">{value}</td>'
            f'</tr>'
        )

    # Add priority keys first
    for k in priority:
        v = specifics.get(k, "").strip()
        if v:
            rows_html += _row(k, v[:80])
            shown.add(k)

    # Add remaining specifics (up to 8 total rows)
    count = len(shown)
    for k, v in specifics.items():
        if count >= 8:
            break
        if k not in shown and not k.startswith("C:") and v.strip():
            rows_html += _row(k, str(v).strip()[:80])
            shown.add(k)
            count += 1

    if not rows_html:
        # Neutral filler for items whose source listing carried no
        # specifics at all — must read correctly for any product type.
        rows_html = _row("Availability", "In stock, ready to ship", last=True)

    return rows_html


def _build_interchange(specifics: dict, brand: str, compat: str) -> str:
    """Build the compatibility & interchange box content.

    Returns "" when there's nothing meaningful to show (no part numbers,
    no extracted fitment) — the caller then omits the whole box, which is
    the normal case for non-automotive products.
    """
    lines = []

    model_keys = ["Model Number", "Manufacturer Part Number", "OE/OEM Part Number", "Part Number"]
    for k in model_keys:
        v = specifics.get(k, "").strip()
        if v:
            lines.append(f"<strong>{k}:</strong> {v}")
            break

    if compat:
        lines.append(f"<strong>Fits:</strong> {compat}")

    interchange_keys = ["Interchange Part Number", "Other Part Number"]
    for k in interchange_keys:
        v = specifics.get(k, "").strip()
        if v:
            lines.append(f"<strong>Interchange Part #:</strong> {v}")
            break

    return " <br>\n        ".join(lines)


# ═══════════════════════════════════════════════════════════════════
#  MAIN PUBLIC FUNCTION
# ═══════════════════════════════════════════════════════════════════

def build_description(
    title:     str,
    brand:     str        = "",
    specifics: dict       = None,
    condition: str        = "New",
    position:  str        = None,
    overview:  str        = None,
    bullets:   list       = None,
    theme:     str        = None,
    colors:    dict       = None,
) -> str:
    """
    Generate a complete eBay listing description in Swyft's HTML template format.

    Parameters
    ----------
    title     : Full item title string.
    brand     : Brand / make name (e.g. "Honda", "Cadillac").  Optional.
    specifics : Dict of item specifics from the eBay API (e.g. {"Material": "Plastic"}).
    condition : "New", "Used", "Refurbished", etc.
    position  : Optional placement badge (e.g. "Rear", "Front Left").
    overview  : Optional per-item overview paragraph (e.g. AI-written) —
                overrides the profile's templated overview when provided.
    bullets   : Optional list of (heading, text) key points — overrides
                the profile's templated Key Points when provided.
    theme     : Colour preset — "dark" (default), "light", or "slate".
    colors    : Optional custom overrides {background, text, accent}.

    Returns
    -------
    str : Complete HTML string ready to paste into eBay's Description field.
    """
    if specifics is None:
        specifics = {}

    pal = resolve_palette(theme, colors)

    # Strip C: prefix from API specifics keys if present
    clean_specifics = {}
    for k, v in specifics.items():
        clean_key = k[2:] if k.startswith("C:") else k
        clean_specifics[clean_key] = v

    profile = _get_profile(title)
    compat  = _extract_compatibility(title, brand, clean_specifics)

    # Position — try specifics first, then passed argument, then title scan
    pos = (
        clean_specifics.get("Placement on Vehicle")
        or clean_specifics.get("Position")
        or position
        or ""
    )
    if not pos:
        for word in ("Rear", "Front", "Left", "Right", "Driver", "Passenger"):
            if word.lower() in title.lower():
                pos = word
                break

    # Condition dot colour — muted, not the old traffic-light badges
    cond_lower = condition.lower()
    if "used" in cond_lower or "pre" in cond_lower:
        cond_colour = pal["cond_used"]
    elif "refurb" in cond_lower:
        cond_colour = pal["cond_refurb"]
    else:
        cond_colour = pal["accent"]

    tech_rows    = _build_tech_table_v2(clean_specifics, pal)
    interchange  = _build_interchange(clean_specifics, brand, compat)
    overview_txt = (overview or "").strip() or profile["overview"]
    cards        = profile["cards"]
    bullets      = bullets or profile["bullets"]

    # Facts strip — short chips summarising condition / brand / position
    fact_chips = [("Condition", condition, cond_colour)]
    if brand:
        fact_chips.append(("Brand", brand, pal["chip_text"]))
    if pos:
        fact_chips.append(("Position", pos, pal["chip_text"]))
    chips_html = "".join(
        f'<span style="display:inline-block; border:1px solid {pal["chip_border"]}; border-radius:999px; '
        f'padding:5px 14px; margin:0 8px 8px 0; font-size:12px; color:{pal["chip_text"]}; background:{pal["chip_bg"]};">'
        f'<span style="color:{color}; font-weight:700;">{label}</span> &nbsp;{value}</span>'
        for label, value, color in fact_chips
    )

    # Feature checklist — two-column list instead of a card grid
    features_html = "".join(
        f"""
      <div style="flex: 1 1 260px; display:flex; gap:10px; align-items:flex-start; padding:12px 0; border-top:1px solid {pal['panel_border']};">
        <span style="flex:0 0 auto; width:20px; height:20px; border-radius:6px; background:{pal['check_bg']}; color:{pal['accent']}; font-size:12px; font-weight:700; display:flex; align-items:center; justify-content:center; margin-top:2px;">✓</span>
        <span style="font-size:13.5px; line-height:1.55; color:{pal['body']};"><strong style="color:{pal['heading']};">{heading}</strong> — {text}</span>
      </div>"""
        for _emoji, heading, text in cards
    )

    # Highlights — numbered list instead of a dark bullet block
    highlights_html = "".join(
        f"""
        <div style="display:flex; gap:10px; padding:9px 0; {"border-top:1px solid " + pal['hairline2'] + ";" if i else ""}">
          <span style="flex:0 0 auto; font-size:12px; font-weight:700; color:{pal['accent']}; width:18px;">{i+1:02d}</span>
          <span style="font-size:13.5px; line-height:1.55; color:{pal['text']};"><strong style="color:{pal['heading']};">{heading}:</strong> {text}</span>
        </div>"""
        for i, (heading, text) in enumerate(bullets)
    )

    # Sections that only make sense when the source data actually provides
    # them (auto-parts fitment, part numbers). Omitted entirely — not shown
    # with filler text — for generic products.
    fits_line = (
        f'<p style="margin:8px 0 0; font-size:13.5px; color:{pal["muted"]};">Fits: {compat}</p>'
        if compat else ""
    )
    interchange_box = (
        f"""<div style="margin-top:26px; background:{pal['panel_bg']}; border:1px solid {pal['panel_border']}; border-radius:10px; padding:16px 18px;">
      <p style="margin:0 0 8px; font-size:11px; font-weight:700; letter-spacing:1.2px; text-transform:uppercase; color:{pal['accent']};">Compatibility &amp; Interchange</p>
      <p style="margin:0; font-size:12.5px; color:{pal['body']}; font-family:'SFMono-Regular', Consolas, 'Courier New', monospace; line-height:1.6;">{interchange}</p>
    </div>"""
        if interchange else ""
    )

    html = f"""<div style="font-family: -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; max-width: 820px; margin: auto; color: {pal['text']}; background:{pal['card_bg']}; border: 1px solid {pal['card_border']}; border-radius: 14px; overflow: hidden;">

  <div style="height:6px; background: linear-gradient(90deg, {pal['accent']} 0%, {pal['accent2']} 50%, {pal['accent']} 100%);"></div>

  <div style="padding: 28px 30px 20px;">
    <p style="margin:0 0 6px; font-size:11px; font-weight:700; letter-spacing:1.5px; text-transform:uppercase; color:{pal['accent']};">Product Listing</p>
    <h1 style="margin:0; font-size:22px; line-height:1.35; color:{pal['heading']}; font-weight:800;">{title}</h1>
    {fits_line}
    <div style="margin-top:16px;">{chips_html}</div>
  </div>

  <div style="padding: 0 30px 26px;">

    <div style="display:flex; flex-wrap:wrap; gap:28px; padding-top:6px;">
      <div style="flex: 1.3; min-width: 280px;">
        <p style="margin:0 0 10px; font-size:11px; font-weight:700; letter-spacing:1.2px; text-transform:uppercase; color:{pal['muted']}; border-bottom:1px solid {pal['panel_border']}; padding-bottom:8px;">Overview</p>
        <p style="font-size: 14px; line-height: 1.75; color: {pal['body']}; margin:0;">{overview_txt}</p>
      </div>

      <div style="flex: 1; min-width: 240px;">
        <p style="margin:0 0 10px; font-size:11px; font-weight:700; letter-spacing:1.2px; text-transform:uppercase; color:{pal['muted']}; border-bottom:1px solid {pal['panel_border']}; padding-bottom:8px;">Specifications</p>
        <table style="width: 100%; font-size: 13px; border-collapse: collapse;">
          <tbody>
            {tech_rows}
          </tbody>
        </table>
      </div>
    </div>

    <div style="margin-top:26px;">
      <p style="margin:0 0 4px; font-size:11px; font-weight:700; letter-spacing:1.2px; text-transform:uppercase; color:{pal['muted']}; border-bottom:1px solid {pal['panel_border']}; padding-bottom:8px;">What's Included</p>
      <div style="display:flex; flex-wrap:wrap; gap:0 24px;">
        {features_html}
      </div>
    </div>

    {interchange_box}

    <div style="margin-top:26px;">
      <p style="margin:0 0 4px; font-size:11px; font-weight:700; letter-spacing:1.2px; text-transform:uppercase; color:{pal['muted']}; border-bottom:1px solid {pal['panel_border']}; padding-bottom:8px;">Key Points</p>
      {highlights_html}
    </div>

  </div>

  <div style="border-top:1px solid {pal['panel_border']}; padding: 14px 30px; display:flex; justify-content:space-between; flex-wrap:wrap; gap:6px; font-size: 11.5px; color: {pal['muted']};">
    <span>Inspected before shipping</span>
    <span>Ships promptly after payment</span>
  </div>
</div>"""

    return html