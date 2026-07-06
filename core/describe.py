"""
describe.py — Listing description generator for ebay_lister_v6
===============================================================
Generates every listing description in Swyft's exact HTML template:
  - Dark navy header with gold title and compatibility line
  - Product Overview (left) + Technical Data table (right)
  - "Why Choose This Part?" 3-card grid
  - Compatibility & Interchange box
  - Key Performance Highlights (dark navy bullet list)
  - Footer bar

USAGE
-----
  from describe import build_description

  html = build_description(
      title       = "Bumper Cover For 2006-2007 Honda Accord Sedan Primed Rear",
      brand       = "Honda",
      specifics   = {"Fitment Type": "Direct Replacement", "Material": "Plastic", "Model Number": "HO1100233C"},
      condition   = "New",
      position    = None,   # e.g. "Rear" — optional, shown in navy badge if present
  )
"""

import re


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

# Default profile used when no keyword match is found
_DEFAULT_PROFILE = {
    "overview": (
        "Restore your vehicle to factory condition with this direct replacement part. "
        "Designed to fit and function exactly like the original equipment component, "
        "it installs without modification and meets or exceeds OEM quality standards. "
        "Every unit is inspected before shipping to ensure correct fitment and reliable performance."
    ),
    "cards": [
        ("🛠️", "Direct Replacement",  "Fits and functions exactly like the original equipment part for a hassle-free repair."),
        ("⚙️", "OEM-Grade Quality",    "Manufactured to meet or exceed original equipment quality and performance standards."),
        ("✅", "Quality Inspected",     "Every unit checked before shipping to ensure correct fitment and reliable operation."),
    ],
    "bullets": [
        ("Direct OEM Fit",           "Engineered to match factory dimensions and mounting points exactly."),
        ("Meets OEM Standards",      "Quality and performance that meets or exceeds original equipment specification."),
        ("No Modification Needed",   "Bolt-on or plug-in replacement — installs with existing hardware."),
        ("Reliable Performance",     "Built for long-term dependable operation in real-world driving conditions."),
        ("Quality Inspected",        "Fitment and function verified on every unit before leaving the warehouse."),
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


def _extract_compatibility(title: str, brand: str, specifics: dict) -> str:
    """
    Build the compatibility line shown in the gold box.
    Tries to extract year range and model from the title first,
    then falls back to brand + specifics.
    """
    # Try to pull year range from title e.g. "2006-2007 Honda Accord"
    year_match = re.search(r"((?:19|20)\d{2})\s*[-–]\s*((?:19|20)\d{2})", title)
    year_str   = f"{year_match.group(1)}-{year_match.group(2)}" if year_match else ""

    # Try to pull model name — word(s) after brand in title
    model_str = ""
    if brand:
        m = re.search(rf"{re.escape(brand)}\s+([\w\s]+?)(?:\s+(?:Primed|CAPA|New|OEM|Front|Rear|Left|Right|sedan|coupe|suv)|$)",
                      title, re.IGNORECASE)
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

    compat = " ".join(parts) if parts else (brand or "Specified vehicles")

    # Add any fitment-related specifics
    fitment_keys = ["Fitment Type", "fitment type", "Placement on Vehicle", "placement on vehicle"]
    for k in fitment_keys:
        v = specifics.get(k, "")
        if v and "specific" in v.lower():
            compat += " (Specific fitment — please verify your model)"
            break

    return compat


def _build_tech_table(specifics: dict) -> str:
    """Build the Technical Data table rows from item specifics."""
    # Priority keys to show first, in this order
    priority = [
        "Fitment Type", "Type", "Material", "Model Number",
        "Placement on Vehicle", "Position", "Surface Finish",
        "Warranty", "OE/OEM Part Number", "Manufacturer Part Number",
    ]

    rows_html = ""
    shown     = set()

    def _row(label, value, last=False):
        border = "" if last else "border-bottom: 1px solid #ddd;"
        return (
            f'<tr style="{border}">'
            f'<td style="padding: 8px; font-weight: bold;">{label}</td>'
            f'<td style="padding: 8px; text-align: right;">{value}</td>'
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
        rows_html = _row("Fitment Type", "Direct Replacement", last=True)

    return rows_html


def _build_interchange(specifics: dict, brand: str, compat: str) -> str:
    """Build the compatibility & interchange box content."""
    lines = []

    model_keys = ["Model Number", "Manufacturer Part Number", "OE/OEM Part Number", "Part Number"]
    for k in model_keys:
        v = specifics.get(k, "").strip()
        if v:
            lines.append(f"<strong>{k}:</strong> {v}")
            break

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

    Returns
    -------
    str : Complete HTML string ready to paste into eBay's Description field.
    """
    if specifics is None:
        specifics = {}

    # Strip C: prefix from API specifics keys if present
    clean_specifics = {}
    for k, v in specifics.items():
        clean_key = k[2:] if k.startswith("C:") else k
        clean_specifics[clean_key] = v

    profile = _get_profile(title)
    compat  = _extract_compatibility(title, brand, clean_specifics)

    # Position badge — try specifics first, then passed argument, then title scan
    pos = (
        clean_specifics.get("Placement on Vehicle")
        or clean_specifics.get("Position")
        or position
        or ""
    )
    # Quick title scan for common position words
    if not pos:
        for word in ("Rear", "Front", "Left", "Right", "Driver", "Passenger"):
            if word.lower() in title.lower():
                pos = word
                break

    position_badge = ""
    if pos:
        position_badge = (
            f'<div style="background: #001F3F; color: #fff; padding: 10px 15px; '
            f'border-radius: 5px; display: inline-block; font-weight: bold; margin-top: 10px;">'
            f'📍 Position: {pos}'
            f'</div>'
        )

    # Condition badge colour
    cond_lower = condition.lower()
    if "used" in cond_lower or "pre" in cond_lower:
        cond_colour = "#856404"
    elif "refurb" in cond_lower:
        cond_colour = "#0c5460"
    else:
        cond_colour = "#155724"

    # Build dynamic sections
    tech_rows    = _build_tech_table(clean_specifics)
    interchange  = _build_interchange(clean_specifics, brand, compat)
    overview_txt = profile["overview"]
    cards        = profile["cards"]
    bullets      = profile["bullets"]

    # Cards HTML
    cards_html = ""
    for emoji, heading, text in cards:
        cards_html += f"""
      <div style="padding: 15px; border: 1px solid #e1e1e1; border-radius: 8px; background: #fff; text-align: center;">
        <div style="font-size: 24px; margin-bottom: 10px;">{emoji}</div>
        <strong style="color: #003366; display: block; margin-bottom: 5px;">{heading}</strong>
        <span style="font-size: 13px; color: #666;">{text}</span>
      </div>"""

    # Bullets HTML
    bullets_html = ""
    for heading, text in bullets:
        bullets_html += f'\n        <li><strong>{heading}:</strong> {text}</li>'

    # Condition badge
    condition_badge = (
        f'<span style="background: {cond_colour}; color: #fff; padding: 3px 10px; '
        f'border-radius: 12px; font-size: 12px; font-weight: bold; margin-left: 10px;">'
        f'{condition}</span>'
    )

    html = f"""<div style="font-family: 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; max-width: 850px; margin: auto; color: #333; border: 1px solid #e1e1e1; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 15px rgba(0,0,0,0.1);">

  <div style="background: linear-gradient(135deg, #001F3F 0%, #003366 100%); padding: 30px; text-align: center; color: #FFFFFF;">
    <h1 style="margin: 0; font-size: 28px; letter-spacing: 1px; text-transform: uppercase;">Replacement{condition_badge}</h1>
    <h2 style="margin: 10px 0 0 0; font-size: 24px; color: #FFD700;">🚗 {title}</h2>
    <p style="margin: 5px 0 0 0; font-size: 16px; opacity: 0.9;">Compatible with {brand if brand else 'Specified Vehicles'}</p>
  </div>

  <div style="padding: 25px; background-color: #fdfdfd;">

    <div style="display: flex; flex-wrap: wrap; gap: 20px; margin-bottom: 30px;">

      <div style="flex: 1.2; min-width: 300px;">
        <h3 style="color: #001F3F; border-bottom: 2px solid #FFD700; padding-bottom: 5px; display: inline-block;">Product Overview</h3>
        <p style="font-size: 15px; line-height: 1.8; color: #555;">
          {overview_txt}
        </p>
        {position_badge}
      </div>

      <div style="flex: 0.8; min-width: 300px; background: #f4f7f9; padding: 20px; border-radius: 10px; border: 1px solid #d6e0e9;">
        <h3 style="color: #001F3F; margin-top: 0; font-size: 18px; text-align: center;">Technical Data</h3>
        <table style="width: 100%; font-size: 14px; border-collapse: collapse;">
          <tbody>
            {tech_rows}
          </tbody>
        </table>
      </div>
    </div>

    <h3 style="text-align: center; color: #001F3F; font-size: 24px; margin-bottom: 20px;">Why Choose This Part?</h3>
    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 15px; margin-bottom: 30px;">
      {cards_html}
    </div>

    <div style="background: #FFF9E6; border: 1px dashed #FFD700; padding: 15px; border-radius: 8px; margin-bottom: 30px;">
      <h4 style="margin: 0 0 10px 0; color: #856404; text-transform: uppercase; font-size: 13px;">Compatibility &amp; Interchange</h4>
      <p style="margin: 0; font-size: 13px; color: #666; font-family: 'Courier New', Courier, monospace; line-height: 1.4;">
        {interchange}
      </p>
    </div>

    <div style="background: #001F3F; color: white; padding: 25px; border-radius: 10px;">
      <h3 style="color: #FFD700; margin-top: 0; font-size: 20px;">🚀 Key Performance Highlights</h3>
      <ul style="margin: 0; padding-left: 20px; font-size: 14px; line-height: 1.8;">{bullets_html}
      </ul>
    </div>

  </div>

  <div style="background: #f1f1f1; padding: 15px; text-align: center; font-size: 12px; color: #888;">
    • Quality Inspected • Ready to Ship
  </div>
</div>"""

    return html