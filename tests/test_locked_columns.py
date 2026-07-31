"""
Tests for the locked revise-column policy.

This is a security boundary, not a UX nicety: the /revise-csv endpoint
trusts the client to send the "original" row alongside its edits, so the
server has to decide for itself which columns may change. A regression
here lets a caller rewrite a listing's identity (SKU, category, listing
format) on an eBay revise upload.

The UI keeps its own copy of this list (components/inventory/CsvEditTable.tsx
in listjet-web) purely to grey the fields out — it is NOT the enforcement
point, and these tests exercise the server-side one.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import _is_locked_revise_column, _LOCKED_REVISE_COLUMNS  # noqa: E402


@pytest.mark.parametrize(
    "col", ["CustomLabel", "Category", "Format", "Duration", "ConditionID"]
)
def test_identity_columns_are_locked(col):
    assert _is_locked_revise_column(col) is True


@pytest.mark.parametrize(
    "col",
    [
        "C:Brand",
        "C:MPN",
        "C:Country of Origin",
        "C:Manufacturer Part Number",
        "C:",  # degenerate but still the item-specifics namespace
    ],
)
def test_item_specifics_are_locked_by_prefix(col):
    assert _is_locked_revise_column(col) is True


@pytest.mark.parametrize(
    "col",
    [
        "Title",
        "Description",
        "StartPrice",
        "Quantity",
        "PicURL",
        "Location",
        "PostalCode",
        "Country",
        "DispatchTimeMax",
        "ShippingService-1:Option",
        "ShippingService-1:Cost",
        "ReturnsAcceptedOption",
        "ReturnsWithinOption",
        "ShippingCostPaidByOption",
    ],
)
def test_editable_columns_are_not_locked(col):
    """These are the fields the product actually sells the ability to edit.
    Locking one by accident silently removes a feature."""
    assert _is_locked_revise_column(col) is False


def test_locked_set_is_exactly_the_documented_five():
    """Pinned deliberately. Adding a column here removes a customer's
    ability to edit it, so it should be a conscious change that updates
    this test and the UI's mirrored list together."""
    assert _LOCKED_REVISE_COLUMNS == {
        "CustomLabel",
        "Category",
        "Format",
        "Duration",
        "ConditionID",
    }


def test_prefix_match_is_not_substring_match():
    """'C:' must match only at the START. A column merely containing 'C:'
    somewhere is a normal editable column."""
    assert _is_locked_revise_column("ShippingService-1:Option") is False
    assert _is_locked_revise_column("MyC:Thing") is False
