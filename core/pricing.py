"""
pricing.py — Price calculator for eBay lister v6
==================================================
Converts a supplier (source) price into a safe eBay listing price
after accounting for every fee and cost layer, in the correct order.

Fee stack (applied in this order):
  1. Sales tax on supplier cost  (you pay this when ordering)
  2. eBay Final Value Fee        (eBay deducts from sale price)
  3. Promoted Listings ad rate   (eBay deducts from sale price)
  4. Liberis repayment cut       (Liberis deducts from every payout)
  5. Your target profit margin   (what you want left after all the above)

The formula solves for a listing price P such that:
  P × (1 - ebay_fee - ad_rate - liberis_rate) - supplier_cost × (1 + tax_rate)
  = P × target_margin_rate

Rearranged:
  P = supplier_cost × (1 + tax_rate)
      ─────────────────────────────────────────────────────────────
      1 - ebay_fee - ad_rate - liberis_rate - target_margin_rate

All rates are expressed as decimals (e.g. 13.6% → 0.136).

Public API
----------
  calculate(supplier_price, config=None)  → dict with price + breakdown
  format_breakdown(result)                → human-readable string
  DEFAULT_CONFIG                          → dict of default fee settings
"""

from __future__ import annotations

# ════════════════════════════════════════════════════════════════════
#  DEFAULT FEE CONFIGURATION
#  Override any of these by passing a config dict to calculate().
# ════════════════════════════════════════════════════════════════════

DEFAULT_CONFIG = {
    # Pricing strategy:
    #   "multiplier" — listing price = supplier price × `multiplier`.
    #                  Simple and predictable; the default (2× the source).
    #   "formula"    — solve for a price that leaves `target_margin` after
    #                  the full fee stack below (eBay-calculator style).
    #   "auto"       — same solve as "formula" today; reserved for when
    #                  real post-sale profit reporting ships (not built
    #                  yet — see listjet-web's Pricing tab "Auto" option).
    #                  Anything other than "multiplier" takes this path.
    "strategy":          "multiplier",

    # Used by the "multiplier" strategy. 2.0 = list at double the source price.
    "multiplier":        2.0,

    # eBay Final Value Fee for Motors parts (most parts categories)
    # eBay charges 13.25% on sale price up to $7,500, then 2.35% above.
    # We conservatively use 13.25% for all items under $500.
    "ebay_fee_rate":     0.136,   # eBay FVF, most categories, US rate as of 2026-07

    # Promoted Listings Standard ad rate (you set this in eBay Seller Hub).
    # Default 0 — pass your real rate via the config dict if you run ads.
    "ad_rate":           0.00,

    # Extra per-payout deduction, e.g. revenue-based financing repayment.
    # (Named liberis_rate for historical reasons — the original deployment
    # repaid a Liberis advance at 20%. That was one seller's personal cost;
    # it must never be a default applied to everyone.)
    "liberis_rate":      0.00,

    # Sales tax you pay your supplier when placing the order, as a rate on
    # the supplier price. Default 0 — set your real rate via the config
    # dict (e.g. 0.07 for 7%).
    "tax_rate":          0.00,

    # Your target NET profit margin on the listing price.
    # E.g. 0.15 = you keep 15 cents of every dollar sold (after all fees).
    "target_margin":     0.15,

    # Absolute minimum listing price. Never list below this.
    "min_price":         0.99,

    # Maximum markup multiplier guard — if the formula spits out a price
    # more than this many times the supplier cost, something is wrong.
    # Default: allow up to 10× (1000%) markup.
    "max_multiplier":    10.0,

    # Fixed per-transaction eBay fee (applies to all listings).
    # eBay charges $0.30 per order in some categories. Set 0 if not applicable.
    "ebay_fixed_fee":    0.30,
}


# ════════════════════════════════════════════════════════════════════
#  CORE CALCULATOR
# ════════════════════════════════════════════════════════════════════

def calculate(supplier_price: float, config: dict = None) -> dict:
    """
    Calculate the eBay listing price for a given supplier price.

    Parameters
    ----------
    supplier_price : float
        The price you pay the supplier before tax.
    config : dict, optional
        Override any keys from DEFAULT_CONFIG. Missing keys use defaults.

    Returns
    -------
    dict with keys:
        listing_price   float  — price to put in the CSV
        supplier_cost   float  — supplier_price (input, for reference)
        total_cost      float  — supplier cost after tax
        ebay_fee        float  — eBay Final Value Fee in dollars
        ad_cost         float  — promoted listing cost in dollars
        liberis_cut     float  — Liberis deduction in dollars
        net_profit      float  — your profit in dollars
        margin_pct      float  — your profit as % of listing price
        viable          bool   — False if price < min_price or formula invalid
        reason          str    — explanation if not viable
        config_used     dict   — the full config applied
    """
    cfg = {**DEFAULT_CONFIG, **(config or {})}

    # ── Validate supplier price ──────────────────────────────────────
    try:
        sp = float(supplier_price)
    except (TypeError, ValueError):
        return _error(supplier_price, cfg, "supplier_price is not a number")

    if sp <= 0:
        return _error(sp, cfg, f"supplier_price must be > 0, got {sp}")

    # ── Strategy: simple source-price multiplier ─────────────────────
    if str(cfg.get("strategy", "formula")).lower() == "multiplier":
        return _calculate_multiplier(sp, cfg)

    # ── Validate config rates ────────────────────────────────────────
    total_deduction = cfg["ebay_fee_rate"] + cfg["ad_rate"] + cfg["liberis_rate"] + cfg["target_margin"]
    if total_deduction >= 1.0:
        return _error(sp, cfg,
            f"Fee stack ({total_deduction:.1%}) >= 100% — impossible to price. "
            f"Reduce target_margin or ad_rate.")

    # ── Step 1: Cost you actually pay (supplier + tax) ───────────────
    total_cost = round(sp * (1 + cfg["tax_rate"]), 4)

    # ── Step 2: Solve for listing price P ───────────────────────────
    #
    #   Net to you from sale:
    #     P - P×ebay_fee - P×ad_rate - P×liberis_rate - ebay_fixed_fee
    #   = P × (1 - ebay_fee - ad_rate - liberis_rate) - fixed_fee
    #
    #   Profit = Net - total_cost
    #          = P × net_rate - fixed_fee - total_cost
    #
    #   We want Profit = P × target_margin, so:
    #     P × net_rate - fixed_fee - total_cost = P × target_margin
    #     P × (net_rate - target_margin) = total_cost + fixed_fee
    #     P = (total_cost + fixed_fee) / (net_rate - target_margin)
    #
    net_rate   = 1.0 - cfg["ebay_fee_rate"] - cfg["ad_rate"] - cfg["liberis_rate"]
    denominator = net_rate - cfg["target_margin"]

    if denominator <= 0:
        return _error(sp, cfg,
            f"net_rate ({net_rate:.1%}) <= target_margin ({cfg['target_margin']:.1%}) — "
            f"impossible to price. Reduce fees or margin.")

    raw_price = (total_cost + cfg["ebay_fixed_fee"]) / denominator

    # ── Step 3: Round up to nearest cent ────────────────────────────
    import math
    listing_price = math.ceil(raw_price * 100) / 100

    # ── Step 4: Sanity checks ────────────────────────────────────────
    if listing_price < cfg["min_price"]:
        return _error(sp, cfg,
            f"Calculated price ${listing_price:.2f} < minimum ${cfg['min_price']:.2f}. "
            f"Supplier price too low to list profitably.")

    if listing_price > sp * cfg["max_multiplier"]:
        return _error(sp, cfg,
            f"Calculated price ${listing_price:.2f} is more than "
            f"{cfg['max_multiplier']:.0f}× supplier cost — likely a config error.")

    # ── Step 5: Build breakdown (all dollar amounts at listing_price) ─
    ebay_fee    = round(listing_price * cfg["ebay_fee_rate"] + cfg["ebay_fixed_fee"], 2)
    ad_cost     = round(listing_price * cfg["ad_rate"], 2)
    liberis_cut = round(listing_price * cfg["liberis_rate"], 2)
    net_profit  = round(listing_price - ebay_fee - ad_cost - liberis_cut - total_cost, 2)
    margin_pct  = round((net_profit / listing_price) * 100, 2) if listing_price else 0.0

    return {
        "listing_price": listing_price,
        "supplier_cost": sp,
        "total_cost":    round(total_cost, 2),
        "ebay_fee":      ebay_fee,
        "ad_cost":       ad_cost,
        "liberis_cut":   liberis_cut,
        "net_profit":    net_profit,
        "margin_pct":    margin_pct,
        "viable":        True,
        "reason":        "",
        "config_used":   cfg,
    }


def _calculate_multiplier(sp: float, cfg: dict) -> dict:
    """
    "multiplier" strategy: listing price = supplier price × multiplier.

    The fee breakdown is still computed at the resulting price so the
    caller (and the user) can see what they'd actually keep — the fees
    just don't feed back into the price itself.
    """
    import math

    try:
        mult = float(cfg.get("multiplier", 2.0))
    except (TypeError, ValueError):
        mult = 2.0
    if mult <= 0:
        return _error(sp, cfg, f"multiplier must be > 0, got {mult}")
    if mult > cfg.get("max_multiplier", 10.0):
        return _error(sp, cfg,
            f"multiplier {mult:g}× exceeds the safety cap of "
            f"{cfg['max_multiplier']:g}× — likely a typo.")

    listing_price = math.ceil(sp * mult * 100) / 100
    if listing_price < cfg["min_price"]:
        return _error(sp, cfg,
            f"Calculated price ${listing_price:.2f} < minimum ${cfg['min_price']:.2f}. "
            f"Supplier price too low to list profitably.")

    total_cost  = round(sp * (1 + cfg["tax_rate"]), 2)
    ebay_fee    = round(listing_price * cfg["ebay_fee_rate"] + cfg["ebay_fixed_fee"], 2)
    ad_cost     = round(listing_price * cfg["ad_rate"], 2)
    liberis_cut = round(listing_price * cfg["liberis_rate"], 2)
    net_profit  = round(listing_price - ebay_fee - ad_cost - liberis_cut - total_cost, 2)
    margin_pct  = round((net_profit / listing_price) * 100, 2) if listing_price else 0.0

    return {
        "listing_price": listing_price,
        "supplier_cost": sp,
        "total_cost":    total_cost,
        "ebay_fee":      ebay_fee,
        "ad_cost":       ad_cost,
        "liberis_cut":   liberis_cut,
        "net_profit":    net_profit,
        "margin_pct":    margin_pct,
        "viable":        True,
        "reason":        "",
        "config_used":   cfg,
    }


# ════════════════════════════════════════════════════════════════════
#  FORMATTING HELPER
# ════════════════════════════════════════════════════════════════════

def format_breakdown(result: dict) -> str:
    """
    Return a human-readable breakdown string for a calculate() result.

    Example output:
      Supplier cost : $12.50
      Tax (10%)     : $1.25  → your total cost $13.75
      eBay fee      : $3.15  (13.25% + $0.30 fixed)
      Ad cost       : $0.71  (3.00%)
      Liberis cut   : $4.74  (20.00%)
      ─────────────────────────────
      Listing price : $23.69
      Net profit    : $1.34  (5.66%)
    """
    if not result.get("viable"):
        return f"  [NOT VIABLE] {result.get('reason', 'unknown reason')}"

    cfg = result["config_used"]
    lp  = result["listing_price"]
    lines = [
        f"  Supplier cost  : ${result['supplier_cost']:.2f}",
        f"  Tax ({cfg['tax_rate']:.0%})        : ${result['total_cost'] - result['supplier_cost']:.2f}"
        f"  →  your total cost ${result['total_cost']:.2f}",
        f"  eBay fee       : ${result['ebay_fee']:.2f}"
        f"  ({cfg['ebay_fee_rate']:.2%} + ${cfg['ebay_fixed_fee']:.2f} fixed)",
        f"  Ad cost        : ${result['ad_cost']:.2f}  ({cfg['ad_rate']:.2%})",
        f"  Liberis cut    : ${result['liberis_cut']:.2f}  ({cfg['liberis_rate']:.2%})",
        f"  {'─'*38}",
        f"  Listing price  : ${lp:.2f}",
        f"  Net profit     : ${result['net_profit']:.2f}  ({result['margin_pct']:.2f}%)",
    ]
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════════
#  INTERNAL HELPERS
# ════════════════════════════════════════════════════════════════════

def _error(supplier_price, cfg, reason: str) -> dict:
    return {
        "listing_price": 0.0,
        "supplier_cost": supplier_price,
        "total_cost":    0.0,
        "ebay_fee":      0.0,
        "ad_cost":       0.0,
        "liberis_cut":   0.0,
        "net_profit":    0.0,
        "margin_pct":    0.0,
        "viable":        False,
        "reason":        reason,
        "config_used":   cfg,
    }