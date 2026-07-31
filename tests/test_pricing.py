"""
Tests for core/pricing.py — the money path.

These cover pure functions only (no network, no eBay, no Supabase). The
point is that a bad refactor of the pricing maths gets caught here rather
than by a customer discovering their listings were priced below cost.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

import pricing  # noqa: E402


# ── multiplier strategy ────────────────────────────────────────────────

def test_multiplier_doubles_supplier_price_by_default():
    r = pricing.calculate(10.0, {"strategy": "multiplier"})
    assert r["viable"] is True
    assert r["listing_price"] == 20.0


def test_multiplier_respects_custom_multiplier():
    r = pricing.calculate(10.0, {"strategy": "multiplier", "multiplier": 2.5})
    assert r["listing_price"] == 25.0


def test_multiplier_refuses_when_below_min_price():
    """0.10 x 2 = 0.20, under the 0.99 floor.

    The contract is REFUSE, not clamp: it returns viable=False with a
    reason rather than quietly listing at 0.99. That's the safer choice —
    clamping up would invent a price the seller never chose and could
    still be under their true cost. Callers must check `viable`; a
    not-viable result carries listing_price 0.0, which would be a live
    listing at $0.00 if anyone treated it as a price.
    """
    r = pricing.calculate(0.10, {"strategy": "multiplier", "multiplier": 2.0})
    assert r["viable"] is False
    assert "too low to list profitably" in r["reason"]
    assert r["listing_price"] == 0.0


def test_multiplier_viable_just_above_the_floor():
    # 0.50 x 2 = 1.00, clears the 0.99 minimum.
    r = pricing.calculate(0.50, {"strategy": "multiplier", "multiplier": 2.0})
    assert r["viable"] is True
    assert r["listing_price"] == 1.00


def test_multiplier_rejects_absurd_multiplier():
    """Guards against a typo like 200 instead of 2.0 pricing everything
    100x too high."""
    r = pricing.calculate(10.0, {"strategy": "multiplier", "multiplier": 200.0})
    assert r["viable"] is False
    assert "safety cap" in r["reason"]


# ── formula strategy ───────────────────────────────────────────────────

def test_formula_leaves_the_requested_margin():
    """The whole point of the formula: after every fee, the seller keeps
    target_margin of the listing price. If this drifts, sellers lose money
    on every listing without any visible error."""
    cfg = {
        "strategy": "formula",
        "ebay_fee_rate": 0.136,
        "ad_rate": 0.0,
        "liberis_rate": 0.0,
        "tax_rate": 0.0,
        "target_margin": 0.15,
        "ebay_fixed_fee": 0.30,
    }
    r = pricing.calculate(10.0, cfg)
    assert r["viable"] is True
    # Recompute the margin independently from the returned price rather than
    # trusting the reported margin_pct — otherwise a bug in both the solve
    # and the reporting would cancel out and the test would pass.
    p = r["listing_price"]
    net = p - (p * 0.136) - 0.30 - 10.0
    assert net / p == pytest.approx(0.15, abs=0.01)


def test_formula_applies_supplier_tax_to_cost():
    base = pricing.calculate(10.0, {"strategy": "formula", "tax_rate": 0.0})
    taxed = pricing.calculate(10.0, {"strategy": "formula", "tax_rate": 0.10})
    assert taxed["listing_price"] > base["listing_price"]


def test_formula_ad_rate_raises_price():
    no_ads = pricing.calculate(10.0, {"strategy": "formula", "ad_rate": 0.0})
    with_ads = pricing.calculate(10.0, {"strategy": "formula", "ad_rate": 0.05})
    assert with_ads["listing_price"] > no_ads["listing_price"]


def test_impossible_fee_stack_is_not_viable():
    """Fees + margin >= 100% has no solution. It must fail loudly rather
    than emitting a negative or absurd price."""
    r = pricing.calculate(10.0, {
        "strategy": "formula",
        "ebay_fee_rate": 0.5,
        "ad_rate": 0.3,
        "target_margin": 0.4,
    })
    assert r["viable"] is False
    assert r["reason"]


# ── input validation ───────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [0, -1, -0.01])
def test_non_positive_supplier_price_rejected(bad):
    r = pricing.calculate(bad)
    assert r["viable"] is False


@pytest.mark.parametrize("bad", ["abc", None, "", object()])
def test_non_numeric_supplier_price_rejected(bad):
    r = pricing.calculate(bad)
    assert r["viable"] is False


def test_default_fee_rate_is_the_published_ebay_rate():
    """Guards the 13.25 -> 13.6 alignment. If someone reverts one side of
    the fee constant, the tool and the fee calculator silently disagree
    again and every generated price is under-costed."""
    assert pricing.DEFAULT_CONFIG["ebay_fee_rate"] == 0.136
