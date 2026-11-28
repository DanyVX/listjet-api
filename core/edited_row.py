"""Validation of editable fields before producing an eBay revise CSV."""
from decimal import Decimal, InvalidOperation
import re


def validate_edited_row(edits: dict[str, str]) -> dict[str, str]:
    errors = {}
    title = edits.get("Title")
    if title is not None and (not title.strip() or len(title.encode("utf-16-le")) // 2 > 80):
        errors["Title"] = "Title is required and must be at most 80 characters."
    price = edits.get("StartPrice")
    if price is not None:
        try:
            if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", price.strip()):
                raise InvalidOperation
            n = Decimal(price.strip())
            if not n.is_finite() or n <= 0:
                raise InvalidOperation
        except InvalidOperation:
            errors["StartPrice"] = "Enter a price greater than zero."
    quantity = edits.get("Quantity")
    if quantity is not None and (not re.fullmatch(r"[0-9]+", quantity.strip()) or len(quantity.strip().lstrip("0")) > 16 or int(quantity.strip().lstrip("0") or "0") < 1 or int(quantity.strip().lstrip("0") or "0") > 9007199254740991):
        errors["Quantity"] = "Enter a whole quantity of at least 1."
    return errors
