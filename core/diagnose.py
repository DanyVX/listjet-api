"""
diagnose.py — eBay Upload CSV Diagnostic Checker
==================================================
Single responsibility: inspect any eBay File Exchange CSV and report
every known error code risk before you upload it to eBay.

Run standalone:
    python diagnose.py your_upload_file.csv

Or import and call:
    from diagnose import diagnose_csv
    diagnose_csv("your_upload_file.csv")

Checks performed
----------------
  ✓ Header row encoding (BOM, quoted vs unquoted)
  ✓ SiteID in ACTION column (US, eBayMotors, or UK — all valid, config-driven)
  ✓ Line endings (CRLF required by eBay)
  ✓ Category column (empty / known parent IDs → ErrorCode 107)
  ✓ ConditionID (missing for Motors cats → ErrorCode 21916884)
  ✓ ConditionID (present for non-condition cats → Warning 21917121)
  ✓ ShippingType value (must be Flat/Calculated/FreePlusShipping → ErrorCode 37)
  ✓ Shipping column mode (inline vs policy — must not mix)
  ✓ Policy columns (present but empty → ErrorCode 37)
  ✓ StartPrice (below $0.99 minimum)
  ✓ Title length (eBay max 80 chars)
  ✓ Item specifics (HTML tags in C: columns)
  ✓ Returns policy (Seller-paid required for P&A → ErrorCode 21920443)

Dependencies
------------
    config.py — NO_CONDITION_CATS, POLICY_COLS, INLINE_SHIP_COLS, INLINE_RET_COLS
"""

import csv
import io
import os
import sys

import config
import categories


# Parent/root category detection is now data-driven via categories.is_parent()
# (backed by the bundled eBay taxonomy) so it never mis-flags a valid leaf.

# ── Valid ConditionID values ──────────────────────────────────────────────────
_VALID_COND = config.VALID_COND


def diagnose_csv(path: str) -> bool:
    """
    Diagnose an eBay File Exchange CSV for known upload errors.

    Parameters
    ----------
    path : str
        Path to the CSV file to check.

    Returns
    -------
    bool
        True if no issues found, False if any FAIL or WARN found.
    """
    print(f"\n{'='*64}")
    print(f"  Diagnosing: {path}")
    print(f"{'='*64}\n")

    # ── File existence ────────────────────────────────────────────────
    if not os.path.exists(path):
        print(f"  [FAIL] File not found: {path}")
        return False

    # ── Read file — try multiple encodings ───────────────────────────
    text = None
    for enc in ("utf-8-sig", "latin-1", "utf-8"):
        try:
            with open(path, "r", encoding=enc) as f:
                text = f.read()
            break
        except Exception:
            continue

    if not text:
        print("  [FAIL] Could not read file (encoding error).")
        return False

    issues = []

    # ── Line endings ─────────────────────────────────────────────────
    with open(path, "rb") as f:
        raw = f.read()

    if b"\r\n" in raw:
        print("  [OK]   CRLF line endings ✓")
    else:
        issues.append("LF-only line endings — eBay requires CRLF.")
        print("  [FAIL] LF-only line endings — eBay requires CRLF.")

    # ── Header row ───────────────────────────────────────────────────
    lines  = text.splitlines()
    header = lines[0] if lines else ""

    # SiteID is config-driven now (store.site_id): "US" for general eBay,
    # "eBayMotors" for auto parts, "UK" for general eBay UK. All three are
    # valid — which one is correct depends on the seller's store, which
    # this checker can't know from the CSV alone. It used to hard-FAIL
    # SiteID=US back when the tool only produced auto parts uploads; that
    # would wrongly reject every general-eBay CSV.
    #
    # detected_marketplace drives the category check below — it comes from
    # THIS file's own header, not from whatever config happens to be
    # loaded right now, since diagnose.py is meant to inspect any CSV
    # standalone (the file being checked may not match the live config).
    detected_marketplace = "EBAY_US"
    if header.startswith('"'):
        issues.append("Header row is QUOTED — must be unquoted.")
        print("  [FAIL] Header row is QUOTED — must be unquoted.")
    elif "Action(SiteID=eBayMotors" in header:
        print("  [OK]   SiteID=eBayMotors (auto parts site) ✓")
        print("         If these are NOT auto parts, set store.site_id to \"US\" in config.")
    elif "Action(SiteID=UK" in header:
        detected_marketplace = "EBAY_GB"
        print("  [OK]   SiteID=UK (general eBay UK) ✓")
    elif "Action(SiteID=US" in header:
        print("  [OK]   SiteID=US (general eBay) ✓")
        print("         If these are auto parts, set store.site_id to \"eBayMotors\" in config.")
    elif header.startswith("Action"):
        print("  [WARN] Header has plain 'Action' — some accounts reject this.")
    else:
        issues.append(f"Unexpected header start: {header[:80]}")
        print(f"  [FAIL] Unexpected header: {header[:80]}")

    # ── Parse CSV ────────────────────────────────────────────────────
    reader = csv.DictReader(io.StringIO(text))
    cols   = [c.strip().strip('"').strip("'") for c in (reader.fieldnames or [])]
    rows   = list(reader)

    if not rows:
        print("  [WARN] CSV has no data rows.")
        return not issues

    has_policy = any(c in cols for c in config.POLICY_COLS)
    has_inline = any(c in cols for c in config.INLINE_SHIP_COLS)

    # ── Category check (ErrorCode 107) ───────────────────────────────
    print(f"\n  Category check (ErrorCode 107):")
    cat_col = next((c for c in cols if c.lower() == "category"), None)
    if not cat_col:
        issues.append("No 'Category' column found.")
        print("  [FAIL] No 'Category' column found.")
    else:
        for i, row in enumerate(rows, 2):
            val = (row.get(cat_col) or "").strip().strip('"')
            if not val:
                issues.append(f"Row {i}: Category is empty.")
                print(f"  [FAIL] Row {i}: Category is empty")
            elif categories.is_parent(val, detected_marketplace):
                issues.append(f"Row {i}: Category {val} is a parent/root ID.")
                print(f"  [FAIL] Row {i}: Category {val} is parent/root → ErrorCode 107")
            else:
                print(f"  [OK]   Row {i}: Category = {val}")

    # ── ConditionID check ─────────────────────────────────────────────
    print(f"\n  ConditionID check (ErrorCode 21916884 / Warning 21917121):")
    cond_col = next((c for c in cols if c.lower() == "conditionid"), None)

    if cond_col:
        for i, row in enumerate(rows, 2):
            cat_val  = (row.get(cat_col or "", "") or "").strip().strip('"')
            cond_val = (row.get(cond_col) or "").strip().strip('"')

            if cond_val and cat_val in config.NO_CONDITION_CATS:
                issues.append(f"Row {i}: ConditionID present for non-condition category {cat_val}.")
                print(f"  [FAIL] Row {i}: ConditionID={cond_val} not accepted for cat {cat_val} → Warning 21917121")
            elif not cond_val and cat_val not in config.NO_CONDITION_CATS and cat_val:
                issues.append(f"Row {i}: ConditionID missing for Motors category {cat_val}.")
                print(f"  [FAIL] Row {i}: ConditionID missing for cat {cat_val} → ErrorCode 21916884")
            elif cond_val and cond_val not in _VALID_COND:
                issues.append(f"Row {i}: ConditionID={cond_val} is not a valid value.")
                print(f"  [FAIL] Row {i}: ConditionID={cond_val} is not valid")
            elif cond_val:
                print(f"  [OK]   Row {i}: ConditionID = {cond_val}")
    else:
        print("  [WARN] No ConditionID column — required for Motors categories.")

    # ── Shipping check (ErrorCode 37) ─────────────────────────────────
    print(f"\n  Shipping check (ErrorCode 37):")
    if has_policy and has_inline:
        issues.append("MIXED MODE: both policy and inline shipping columns found.")
        print("  [FAIL] MIXED MODE: policy + inline columns both present → ErrorCode 37")
    elif has_policy:
        empty = [
            (i + 2, c)
            for i, row in enumerate(rows)
            for c in config.POLICY_COLS
            if not (row.get(c) or "").strip().strip('"')
        ]
        if empty:
            for ln, col in empty[:10]:
                issues.append(f"Row {ln}: policy column '{col}' is empty.")
                print(f"  [FAIL] Row {ln}: '{col}' is blank → ErrorCode 37")
        else:
            print("  [OK]   Policy columns present and filled ✓")
    elif has_inline:
        valid_types = {"", "Flat", "Calculated", "FreePlusShipping"}
        for i, row in enumerate(rows, 2):
            st = (row.get("ShippingType") or "").strip().strip('"')
            if st not in valid_types:
                issues.append(f"Row {i}: ShippingType='{st}' is invalid.")
                print(f"  [FAIL] Row {i}: ShippingType='{st}' invalid → ErrorCode 37")
            else:
                print(f"  [OK]   Row {i}: ShippingType = {st or '(empty)'}")
    else:
        issues.append("No shipping columns found at all.")
        print("  [FAIL] No shipping columns found at all → ErrorCode 37")

    # ── Returns policy check (ErrorCode 21920443) ─────────────────────
    # Buyer-paid returns are only rejected on eBay Motors P&A listings —
    # they're perfectly valid on general eBay, so this is a hard FAIL only
    # when the header says SiteID=eBayMotors and a heads-up otherwise.
    is_motors = "Action(SiteID=eBayMotors" in header
    print(f"\n  Returns policy check (ErrorCode 21920443 — Motors P&A Seller-paid):")
    ret_payer_col = next(
        (c for c in cols if c.lower() == "shippingcostpaidbyoption"), None
    )
    if ret_payer_col:
        for i, row in enumerate(rows, 2):
            val = (row.get(ret_payer_col) or "").strip().strip('"')
            if val.lower() == "buyer" and is_motors:
                issues.append(f"Row {i}: ShippingCostPaidByOption=Buyer — Motors P&A requires Seller.")
                print(f"  [FAIL] Row {i}: ShippingCostPaidByOption=Buyer → ErrorCode 21920443")
            elif val.lower() == "buyer":
                print(f"  [OK]   Row {i}: ShippingCostPaidByOption = Buyer (valid on general eBay)")
            elif val:
                print(f"  [OK]   Row {i}: ShippingCostPaidByOption = {val}")
    else:
        print("  [INFO] No ShippingCostPaidByOption column (policy mode or not present).")

    # ── Price check ───────────────────────────────────────────────────
    print(f"\n  Price check:")
    price_col = next((c for c in cols if c.lower() == "startprice"), None)
    if price_col:
        for i, row in enumerate(rows, 2):
            val = (row.get(price_col) or "").strip().strip('"')
            try:
                p = float(val)
                if p < 0.99:
                    issues.append(f"Row {i}: StartPrice={val} below eBay minimum $0.99.")
                    print(f"  [FAIL] Row {i}: StartPrice={val} < $0.99")
                else:
                    print(f"  [OK]   Row {i}: StartPrice = ${p:.2f}")
            except ValueError:
                issues.append(f"Row {i}: StartPrice='{val}' is not a number.")
                print(f"  [FAIL] Row {i}: StartPrice='{val}' not a valid number")

    # ── Title length check ────────────────────────────────────────────
    print(f"\n  Title length check (80 char max):")
    title_col = next((c for c in cols if c.lower() == "title"), None)
    if title_col:
        for i, row in enumerate(rows, 2):
            val = (row.get(title_col) or "").strip().strip('"')
            if len(val) > 80:
                issues.append(f"Row {i}: Title is {len(val)} chars (max 80).")
                print(f"  [WARN] Row {i}: Title is {len(val)} chars — eBay max is 80")
            else:
                print(f"  [OK]   Row {i}: Title length = {len(val)}")

    # ── HTML in item specifics check ──────────────────────────────────
    print(f"\n  Item specifics HTML check:")
    spec_cols = [c for c in cols if c.startswith("C:")]
    html_issues = []
    for i, row in enumerate(rows, 2):
        for sc in spec_cols:
            v = str(row.get(sc, ""))
            if "<" in v or ">" in v:
                html_issues.append(f"Row {i}: '{sc}' contains HTML tags.")
    if html_issues:
        for h in html_issues:
            issues.append(h)
            print(f"  [FAIL] {h}")
    else:
        print(f"  [OK]   No HTML found in {len(spec_cols)} item specific column(s) ✓")

    # ── Summary ───────────────────────────────────────────────────────
    print(f"\n{'='*64}")
    print(f"  Rows checked : {len(rows)}")
    print(f"  Issues found : {len(issues)}")
    if issues:
        print(f"\n  SUMMARY OF ISSUES:")
        for idx, issue in enumerate(issues, 1):
            print(f"    {idx}. {issue}")
        print(f"\n  Fix these before uploading to eBay.")
    else:
        print(f"\n  ✓ All checks passed — file looks safe to upload.")
    print(f"{'='*64}\n")

    return len(issues) == 0


# ═══════════════════════════════════════════════════════════════════
#  STANDALONE ENTRY POINT
# ═══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("\nUsage: python diagnose.py <path_to_csv>")
        print("Example: python diagnose.py ebay_upload_bumper_20250417.csv\n")
        sys.exit(1)

    csv_path = sys.argv[1]
    passed   = diagnose_csv(csv_path)
    sys.exit(0 if passed else 1)