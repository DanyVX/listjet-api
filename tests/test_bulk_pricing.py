"""
Tests for build.apply_bulk_pricing — batch-wide price adjustments.

Locked items are the sharp edge here: a seller who hand-sets a price and
then runs a bulk adjustment must NOT have that price overwritten. Getting
that wrong silently changes prices the seller deliberately chose.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

import build  # noqa: E402


def row(item_id: str, price: float) -> dict:
    return {"_seller_item_id": item_id, "_listing_price": price, "StartPrice": f"{price:.2f}"}


def test_percentage_increase():
    rows = [row("1", 100.0)]
    summary = build.apply_bulk_pricing(rows, {"bulk_adjust_pct": 10})
    assert rows[0]["_listing_price"] == 110.0
    assert summary["adjusted"] == 1


def test_percentage_decrease():
    rows = [row("1", 100.0)]
    build.apply_bulk_pricing(rows, {"bulk_adjust_pct": -15})
    assert rows[0]["_listing_price"] == 85.0


def test_locked_items_are_never_touched():
    rows = [row("keep-me", 100.0), row("adjust-me", 100.0)]
    summary = build.apply_bulk_pricing(
        rows, {"bulk_adjust_pct": 50, "locked_items": ["keep-me"]}
    )
    assert rows[0]["_listing_price"] == 100.0, "locked row was modified"
    assert rows[1]["_listing_price"] == 150.0
    assert summary["locked"] == 1
    assert summary["adjusted"] == 1


def test_round_99():
    rows = [row("1", 42.37)]
    build.apply_bulk_pricing(rows, {"round_99": True})
    assert rows[0]["_listing_price"] == 42.99


def test_round_99_below_one_dollar_floors_to_99c():
    rows = [row("1", 0.42)]
    build.apply_bulk_pricing(rows, {"round_99": True})
    assert rows[0]["_listing_price"] == 0.99


def test_min_price_clamp():
    rows = [row("1", 5.00)]
    build.apply_bulk_pricing(rows, {"min_price": 10.0})
    assert rows[0]["_listing_price"] == 10.0


def test_max_price_clamp():
    rows = [row("1", 500.00)]
    build.apply_bulk_pricing(rows, {"max_price": 100.0})
    assert rows[0]["_listing_price"] == 100.0


def test_startprice_string_stays_in_sync():
    """StartPrice is what actually lands in the CSV — if it drifts from
    _listing_price, the UI shows one number and eBay gets another."""
    rows = [row("1", 100.0)]
    build.apply_bulk_pricing(rows, {"bulk_adjust_pct": 10})
    assert rows[0]["StartPrice"] == "110.00"
    assert float(rows[0]["StartPrice"]) == rows[0]["_listing_price"]


@pytest.mark.parametrize("garbage", ["abc", None])
def test_garbage_percentage_is_a_no_op(garbage):
    rows = [row("1", 100.0)]
    build.apply_bulk_pricing(rows, {"bulk_adjust_pct": garbage})
    assert rows[0]["_listing_price"] == 100.0


def test_price_never_goes_negative():
    rows = [row("1", 10.0)]
    build.apply_bulk_pricing(rows, {"bulk_adjust_pct": -500})
    assert rows[0]["_listing_price"] >= 0.0
