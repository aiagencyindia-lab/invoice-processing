import ast
import re
from pathlib import Path

import pytest

from invoice_processing.extraction_gate import (
    STOP_CODES,
    UNCHECKABLE_STEPS,
    GateFailure,
    _dates_in,
    check,
    flat,
    is_uncheckable,
    printed,
    retry_note,
)

GOOD_GSTIN = "27AAPFU0939F1ZV"  # checksum-valid
CUSTOMER_GSTIN = "27AAACB1234C1ZF"  # checksum-valid
BAD_GSTIN = "27AAAAA0000A1Z0"  # fails the checksum
AUDIT = (
    Path(__file__).resolve().parents[1]
    / "docs/superpowers/specs/2026-12-08-inkling-field-audit.md"
)


def line(desc, hsn, qty, unit, price, amount, **over):
    return {
        "description": desc,
        "hsn_sac": hsn,
        "quantity": qty,
        "unit": unit,
        "unit_price": price,
        "amount_ex_tax": amount,
        "tax_rate": 0.18,
    } | over


def valid_invoice(**over):
    got = {
        "document_type": "tax_invoice",
        "invoice_count": 1,
        "invoice_number": "INV-2041",
        "invoice_date": "2026-01-05",
        "po_number": "PO-7788",
        "work_authorization_reference": "WO-55",
        "project": "Tower B Phase 2",
        "service_period_start": "2025-12-01",
        "service_period_end": "2025-12-31",
        "vendor_name": "Acme Industries Pvt Ltd",
        "vendor_tax_id": GOOD_GSTIN,
        "customer_name": "Beta Traders LLP",
        "customer_tax_id": CUSTOMER_GSTIN,
        "place_of_supply": "27-Maharashtra",
        "currency": "INR",
        "line_items": [
            line("Widget assembly", "8471", 10, "Nos", 100.0, 1000.0),
            line("Gadget service", "998314", 2.5, "Hrs", 1000.2, 2500.5),
        ],
        "other_charges": [],
        "subtotal": 3500.5,
        "discount": 0,
        "round_off": 0,
        "invoice_total_ex_tax": 3500.5,
        "cgst_amount": 315.05,
        "sgst_amount": 315.05,
        "igst_amount": 0,
        "tax_amount": 630.1,
        "invoice_total_inc_tax": 4130.6,
    }
    return got | over


def money(x):
    return f"{x:,.2f}"


def text_for(g):
    """The invoice as pdfplumber would print it."""
    rows = "\n".join(
        f"{i} {ln['description']} {ln['hsn_sac']} {ln['quantity']:g} "
        f"{ln['unit']} {money(ln['unit_price'])} {money(ln['amount_ex_tax'])}"
        for i, ln in enumerate(g["line_items"], 1)
    )
    charges = "".join(
        f"{c['description']} {money(c['amount'])}\n" for c in g["other_charges"]
    )
    terms = "Goods once sold will not be taken back. " * 10
    return f"""TAX INVOICE
Acme Industries Pvt Ltd
12 MIDC Road, Pune
GSTIN: {g["vendor_tax_id"]}
Invoice No: {g["invoice_number"]}   Date: 05/01/2026
PO No: {g["po_number"]}
Work Order: {g["work_authorization_reference"]}
{terms}
Bill To:
Beta Traders LLP
GSTIN: {g["customer_tax_id"]}
Place of Supply: {g["place_of_supply"]}
Project: Tower B Phase 2
Service Period: 01/12/2025 to 31/12/2025
Sr Description HSN Qty Unit Rate Amount
{rows}
Subtotal {money(g["subtotal"])}
{charges}CGST @9% {money(g["cgst_amount"])}
SGST @9% {money(g["sgst_amount"])}
Total INR {money(g["invoice_total_inc_tax"])}
"""


TEXT = text_for(valid_invoice())


def codes(got, text=TEXT, read_by="pdfplumber"):
    return [f.code for f in check(got, text, read_by)]


def lines_with(i, **over):
    lines = [dict(ln) for ln in valid_invoice()["line_items"]]
    lines[i] |= over
    return lines


def test_clean_invoice_has_no_failures():
    assert check(valid_invoice(), TEXT, "pdfplumber") == []


def test_text_layer_bad_gstin_is_certain():
    got = valid_invoice(vendor_tax_id=BAD_GSTIN)
    fs = check(got, TEXT.replace(GOOD_GSTIN, BAD_GSTIN), "pdfplumber")
    assert any(f.code == "gstin_checksum" and f.certain for f in fs)


@pytest.mark.parametrize(
    "fragment",
    [
        GOOD_GSTIN[:-1],  # truncated: 27AAPFU0939F1Z
        GOOD_GSTIN[2:12],  # the embedded PAN
        GOOD_GSTIN[2:],  # the state code dropped
    ],
)
def test_text_layer_gstin_fragment_is_suspect_and_retried(fragment):
    """A piece of a valid printed GSTIN is a misread, not a bad invoice: no
    certain failure, and not a stop, so the neutral retry gets a chance."""
    fs = check(valid_invoice(vendor_tax_id=fragment), TEXT, "pdfplumber")
    assert fs and all(not f.certain for f in fs)
    assert not any(f.code in STOP_CODES for f in fs)
    note = retry_note(fs)
    assert "vendor_tax_id" in note and "GSTIN check" not in note


def test_bad_gstin_inside_a_longer_token_is_not_certain():
    text = TEXT.replace(GOOD_GSTIN, BAD_GSTIN + "X")
    fs = check(valid_invoice(vendor_tax_id=BAD_GSTIN), text, "pdfplumber")
    assert fs and all(not f.certain for f in fs)


def test_non_gstin_token_printed_whole_is_not_certain():
    """A 15-character token that is no GSTIN (an e-invoice Ack No) read as the
    tax id is our misread: never a certain stop, so never a rejection."""
    ack = "112410123456789"
    text = TEXT + f"\nAck No: {ack}\n"
    fs = check(valid_invoice(vendor_tax_id=ack), text, "pdfplumber")
    assert fs and all(not f.certain for f in fs)
    assert not any(f.code in STOP_CODES for f in fs)


def test_ocr_bad_gstin_is_suspect():
    got = valid_invoice(vendor_tax_id=BAD_GSTIN)
    for read_by in ("vision", "gemini"):
        fs = check(got, TEXT.replace(GOOD_GSTIN, BAD_GSTIN), read_by)
        assert fs and all(not f.certain for f in fs)


def test_value_not_printed_is_suspect():
    fs = check(valid_invoice(po_number="PO-9999"), TEXT, "pdfplumber")
    assert "not_printed" in [f.code for f in fs]
    assert all(not f.certain for f in fs)


def test_amount_with_spaces_not_glued():
    assert printed(4897.80, flat("Total 4,897.80 18%"), amount=True)


def test_stops():
    cases = [
        (valid_invoice(document_type="quotation"), "not_tax_invoice"),
        (valid_invoice(invoice_count=2), "more_than_one_invoice"),
        (valid_invoice(line_items=[]), "no_line_items"),
    ]
    for got, code in cases:
        assert code in codes(got)


def test_arithmetic_failures():
    assert "tax_parts" in codes(
        valid_invoice(tax_amount=700.0, invoice_total_inc_tax=4200.6)
    )
    one_line = valid_invoice(line_items=valid_invoice()["line_items"][:1])
    assert "lines_subtotal" in codes(one_line)


def test_other_charges_reconcile_lines():
    got = valid_invoice(
        other_charges=[{"description": "Freight", "amount": 100.0}],
        invoice_total_ex_tax=3600.5,
        cgst_amount=324.05,
        sgst_amount=324.05,
        tax_amount=648.1,
        invoice_total_inc_tax=4248.6,
    )
    assert check(got, text_for(got), "pdfplumber") == []


# One field broken per case; every new code is suspect.
BROKEN = [
    # R1
    ("vendor_name_unknown", {"vendor_name": "UNKNOWN"}, "required_missing"),
    ("invoice_date_missing", {"invoice_date": None}, "required_missing"),
    # R2
    ("gstin_omitted", {"vendor_tax_id": None}, "omitted_but_printed"),
    ("po_omitted", {"po_number": None}, "omitted_but_printed"),
    (
        "wa_omitted",
        {"work_authorization_reference": None},
        "omitted_but_printed",
    ),
    # R3
    ("brand_prefix", {"vendor_name": "Acme Industries"}, "name_not_printed"),
    ("tail_only", {"vendor_name": "Industries Pvt Ltd"}, "name_not_printed"),
    ("customer", {"customer_name": "Gamma Ltd"}, "name_not_printed"),
    ("project", {"project": "Tower B"}, "name_not_printed"),
    # R4
    ("date_swapped", {"invoice_date": "2026-05-01"}, "date_not_printed"),
    ("period", {"service_period_end": "2025-12-30"}, "date_not_printed"),
    # R5
    ("qty", {"line_items": lines_with(0, quantity=11)}, "line_not_printed"),
    (
        "price",
        {"line_items": lines_with(1, unit_price=1000.25)},
        "line_not_printed",
    ),
    ("hsn", {"line_items": lines_with(0, hsn_sac="847")}, "line_not_printed"),
    (
        "description",
        {"line_items": lines_with(0, description="Widgets")},
        "line_row_mismatch",
    ),
    # Ruling 12: each line is one printed row, columns in order.
    (
        "qty_price_swapped",
        {"line_items": lines_with(1, quantity=1000.2, unit_price=2.5)},
        "line_row_mismatch",
    ),
    (
        "hsn_swapped",
        {
            "line_items": [
                ln | {"hsn_sac": h}
                for ln, h in zip(
                    valid_invoice()["line_items"],
                    ["998314", "8471"],
                    strict=True,
                )
            ]
        },
        "line_row_mismatch",
    ),
    (
        "description_truncated",
        {"line_items": lines_with(0, description="Widget")},
        "line_row_mismatch",
    ),
    ("unit", {"line_items": lines_with(0, unit="lot")}, "line_not_printed"),
    (
        "discount_pct",
        {"line_items": lines_with(0, line_discount_pct=0.1)},
        "line_not_printed",
    ),
    (
        "discount_amt",
        {"line_items": lines_with(0, line_discount=57.0)},
        "line_not_printed",
    ),
    # R6
    (
        "line_product",
        {"line_items": lines_with(1, quantity=2)},
        "line_arithmetic",
    ),
    # R7
    (
        "lump_sum",
        {
            "line_items": [
                line("Gadget service", None, 1, "lot", 3500.5, 3500.5)
            ]
        },
        "not_itemized",
    ),
    (
        "unpriced",
        {
            "line_items": [
                ln | {"quantity": None, "unit_price": None}
                for ln in valid_invoice()["line_items"]
            ]
        },
        "not_itemized",
    ),
    # R8
    ("subtotal_wrong", {"subtotal": 3400.5}, "subtotal_parts"),
    (
        # The old lines_subtotal allows for the discount here; 4.2 does not.
        "discount_no_subtotal",
        {"subtotal": None, "discount": 500.0, "invoice_total_ex_tax": 3000.5},
        "subtotal_parts",
    ),
    ("discount_not_printed", {"discount": 12.34}, "subtotal_parts"),
    # R9
    (
        "rate_percent",
        {"line_items": lines_with(0, tax_rate=18)},
        "tax_rate_slab",
    ),
    # R10
    (
        "rate_missing",
        {"line_items": lines_with(0, tax_rate=None)},
        "line_rate_missing",
    ),
    (
        "hsn_missing",
        {"line_items": lines_with(1, hsn_sac=None)},
        "hsn_missing",
    ),
    (
        "rate_wrong",
        {
            "line_items": [
                ln | {"tax_rate": 0.12} for ln in valid_invoice()["line_items"]
            ]
        },
        "tax_rate_basis",
    ),
    # R11
    (
        "place_not_printed",
        {"place_of_supply": "29-Karnataka"},
        "place_of_supply_split",
    ),
    (
        "split_wrong",
        {"cgst_amount": 0, "sgst_amount": 0, "igst_amount": 630.1},
        "place_of_supply_split",
    ),
    # R12
    ("currency", {"currency": "USD"}, "currency_printed"),
    # R13
    ("invoice_no_cut", {"invoice_number": "2041"}, "identifier_token"),
    ("po_unlabelled", {"po_number": "INV-2041"}, "identifier_token"),
    # R14
    ("same_gstin", {"customer_tax_id": GOOD_GSTIN}, "party_anchor"),
    ("name_swapped", {"vendor_name": "Beta Traders LLP"}, "party_anchor"),
    # R15
    (
        "order",
        {"line_items": valid_invoice()["line_items"][::-1]},
        "line_order",
    ),
]


@pytest.mark.parametrize(
    "over,code", [b[1:] for b in BROKEN], ids=[b[0] for b in BROKEN]
)
def test_broken_field_is_caught(over, code):
    fs = check(valid_invoice(**over), TEXT, "pdfplumber")
    assert code in [f.code for f in fs]
    assert all(not f.certain for f in fs if f.code != "gstin_checksum")


def test_hsn_null_passes_without_an_hsn_label():
    """No HSN/SAC column or label printed: a null hsn_sac is what is printed."""
    got = valid_invoice(
        line_items=[
            ln | {"hsn_sac": None} for ln in valid_invoice()["line_items"]
        ]
    )
    text = text_for(got).replace(" HSN ", " ").replace(" None ", " ")
    assert "hsn_missing" not in codes(got, text)


def test_place_split_uses_printed_place():
    text = TEXT.replace("27-Maharashtra", "29-Karnataka")
    got = valid_invoice(place_of_supply="29-Karnataka")
    assert "place_of_supply_split" in codes(got, text)


def test_name_bounded_by_punctuation_passes():
    text = TEXT.replace(
        "Acme Industries Pvt Ltd\n", "M/s. Acme Industries Pvt. Ltd., Pune\n"
    )
    assert codes(valid_invoice(), text) == []


def test_rs_needs_word_boundary():
    assert codes(valid_invoice(), TEXT.replace("INR", "Rs.")) == []
    assert "currency_printed" in codes(
        valid_invoice(), TEXT.replace("INR", "Mrs")
    )


def test_identifier_punctuation_stripped():
    text = TEXT.replace("INV-2041 ", "INV-2041: ")
    assert codes(valid_invoice(), text) == []


def test_date_forms():
    assert _dates_in(
        "2026-01-05 05/01/2026 6-1-26 7 Jan 2026 08-Jan-2026 January 9, 2026"
    ) == {
        "2026-01-05",
        "2026-01-06",
        "2026-01-07",
        "2026-01-08",
        "2026-01-09",
    }


def test_unchecked_steps_match_audit():
    block = re.search(r"UNCHECKABLE_STEPS = (\{.*\})", AUDIT.read_text())
    assert UNCHECKABLE_STEPS == frozenset(ast.literal_eval(block.group(1)))


def test_is_uncheckable():
    assert is_uncheckable({"step": "1.2"})
    assert is_uncheckable({"step": "2.2", "outcome": "other_customer"})
    assert not is_uncheckable({"step": "2.2", "outcome": "po_not_found"})
    assert not is_uncheckable({"step": "1.4"})
    assert is_uncheckable({"step": "1.4", "outcome": "other_vendor"})
    assert is_uncheckable({"step": "3.2", "outcome": "unknown_vendor"})
    assert not is_uncheckable({"step": "3.2", "outcome": "matched"})


@pytest.mark.parametrize(
    "short,printed_as",
    [
        ("Pipe", "Pipe 25 mm GI"),
        ("Widget", "Widget 2 assembly"),
        ("Cable", "Cable 10 m Cat6"),
        ("Widget", "Widget 2000 series"),
    ],
)
def test_description_cut_before_a_number_fails(short, printed_as):
    text = TEXT.replace("1 Widget assembly 8471", f"1 {printed_as} 8471")
    got = valid_invoice(line_items=lines_with(0, description=short))
    assert "line_row_mismatch" in codes(got, text)
    full = valid_invoice(line_items=lines_with(0, description=printed_as))
    assert codes(full, text) == []


@pytest.mark.parametrize(
    "short,printed_as",
    [("Phase Motor", "3 Phase Motor"), ("mm Pipe", "25 mm Pipe")],
)
def test_description_cut_after_a_number_fails(short, printed_as):
    text = TEXT.replace("1 Widget assembly 8471", f"1 {printed_as} 8471")
    got = valid_invoice(line_items=lines_with(0, description=short))
    assert "line_row_mismatch" in codes(got, text)
    full = valid_invoice(line_items=lines_with(0, description=printed_as))
    assert codes(full, text) == []


def test_wrapped_description_passes():
    lines = lines_with(0, description="Widget assembly with mounting kit")
    got = valid_invoice(line_items=lines)
    text = TEXT.replace(
        "1 Widget assembly 8471", "1 Widget assembly with\nmounting kit 8471"
    )
    assert codes(got, text) == []


ROW1 = "1 Widget assembly 8471"
ROW1_NUMBERS = "8471 10 Nos 100.00 1,000.00"


# Ruling 13: the description must EQUAL its printed cell (score.py marks a
# shorter one wrong). (printed row, extracted description, passes?)
@pytest.mark.parametrize(
    "row,desc,ok",
    [
        # No serial column: a leading number is part of the description.
        ("3 Phase Motor 8471", "3 Phase Motor", True),
        ("3 Phase Motor 8471", "Phase Motor", False),
        ("Widget assembly 8471", "Widget assembly", True),
        # Serial number on its own text line.
        ("1\n3 Phase Motor 8471", "3 Phase Motor", True),
        ("1\n3 Phase Motor 8471", "Phase Motor", False),
        ("1 3\nPhase Motor 8471", "Phase Motor", False),
        # A leading number that is not this line's index is not a serial.
        ("7 Widget assembly 8471", "Widget assembly", False),
        # Wrapped before the numbers: neither text line may be dropped.
        (
            "1 Widget assembly with\nmounting kit 8471",
            "Widget assembly with mounting kit",
            True,
        ),
        ("1 Widget assembly with\nmounting kit 8471", "mounting kit", False),
        (
            "1 Widget assembly with\nmounting kit 8471",
            "Widget assembly with",
            False,
        ),
        ("1 Heavy Duty\nMotor 8471", "Heavy Duty Motor", True),
        ("1 Heavy Duty\nMotor 8471", "Motor", False),
        ("1 Heavy Duty\nMotor 8471", "Heavy Duty", False),
        ("Heavy Duty\nMotor 8471", "Motor", False),
        # A number inside the description equal to the line's own first
        # column is not that column.
        ("1 Pipe 8471 grade 8471", "Pipe 8471 grade", True),
        ("1 Pipe 8471 grade 8471", "Pipe", False),
    ],
)
def test_description_equals_its_printed_cell(row, desc, ok):
    text = TEXT.replace(ROW1, row)
    got = valid_invoice(line_items=lines_with(0, description=desc))
    assert ("line_row_mismatch" not in codes(got, text)) is ok
    if ok:
        assert codes(got, text) == []


# Wrapped after the numbers: the continuation line may not be dropped, even
# when it ends in a number.
@pytest.mark.parametrize("tail", ["mounting kit", "Grade 53"])
def test_continuation_after_the_numbers(tail):
    text = TEXT.replace(
        f"{ROW1} {ROW1_NUMBERS[5:]}",
        f"1 Widget assembly with {ROW1_NUMBERS}\n{tail}",
    )
    assert text != TEXT
    full = lines_with(0, description=f"Widget assembly with {tail}")
    assert codes(valid_invoice(line_items=full), text) == []
    cut = lines_with(0, description="Widget assembly with")
    assert "line_row_mismatch" in codes(valid_invoice(line_items=cut), text)


# A dropped spec line that ends in a number does not bound the row: only a
# money figure (two decimals) or the next serial does.
@pytest.mark.parametrize(
    "row,cut,full",
    [
        (
            f"{ROW1} {ROW1_NUMBERS[5:]}\ndia 25.5",
            "Widget assembly",
            "Widget assembly dia 25.5",
        ),
        (
            f"{ROW1} {ROW1_NUMBERS[5:]}\nCable 4 core 2.5",
            "Widget assembly",
            "Widget assembly Cable 4 core 2.5",
        ),
        (
            f"{ROW1} {ROW1_NUMBERS[5:]}\nSize 300 x 200 x 150",
            "Widget assembly",
            "Widget assembly Size 300 x 200 x 150",
        ),
        (
            f"1 Copper cable 2.5\nsq mm {ROW1_NUMBERS}",
            "sq mm",
            "Copper cable 2.5 sq mm",
        ),
    ],
)
def test_dropped_spec_line_does_not_bound_the_row(row, cut, full):
    text = TEXT.replace(f"{ROW1} {ROW1_NUMBERS[5:]}", row)
    assert text != TEXT
    got = valid_invoice(line_items=lines_with(0, description=cut))
    assert "line_row_mismatch" in codes(got, text)
    got = valid_invoice(line_items=lines_with(0, description=full))
    assert codes(got, text) == []


# The next row's serial closes a row even when that row wraps above its
# numbers.
def test_next_serial_closes_the_row():
    text = TEXT.replace("2 Gadget service 998314", "2 Gadget\nservice 998314")
    assert text != TEXT
    assert codes(valid_invoice(), text) == []


def test_bolt_quantity_inside_description():
    text = TEXT.replace(ROW1, "1 Bolt 10 x 40 8471")
    for desc, ok in (("Bolt 10 x 40", True), ("Bolt", False)):
        got = valid_invoice(line_items=lines_with(0, description=desc))
        assert (codes(got, text) == []) is ok


# The layout of a real text-layer invoice (benchmark MFG-INV-042 and
# TECH-INV-038, trimmed): pdfplumber joins table columns with ONE space.
# The vendor name runs into the document title, Bill To and Ship To print the
# customer name twice on a line, the Work Authorization label wraps around its
# value, dates use dots, and the description column wraps a word a line.
REAL_TEXT = f"""## Page 1

Acme Industries Pvt Ltd TAX INVOICE
AI 12 MIDC Road, Pune 411001, Maharashtra
GSTIN: {GOOD_GSTIN}
billing@acme.example | +91 74996 58056
Invoice No. INV-2041 Invoice Date 05.01.2026
PO Reference PO-7788 Place of Supply 27-Maharashtra
Work WO-55 Project Tower B Phase 2
Authorization
Service Period 01.12.2025 to 31.12.2025 Reverse Charge No
Bill To Ship To / Service Location
Beta Traders LLP Beta Traders LLP
Plot 112, GIDC Industrial Estate Phase II, Plot 112, GIDC Industrial Estate Phase II,
GSTIN: {CUSTOMER_GSTIN}
# Description HSN/SACQty Unit Rate Disc. Taxable Amt GST % CGST SGST
1 Widget 8471 10 Nos 100.00 - 1,000.00 18% 90.00 90.00
assembly
2 Gadget 998314 2.5 Hrs 1,000.20 - 2,500.50 18% 225.05 225.05
service
Sub Total ₹3,500.50
CGST ₹315.05
SGST ₹315.05
GRAND TOTAL ₹4,130.60
Bank Details We declare that this invoice shows the actual price of the
Beneficiary: Acme Industries Pvt Ltd goods/services described and that all
IFSC: DTBK0117671 For Acme Industries Pvt Ltd
Authorised Signatory
"""


def test_real_text_layer_layout_passes():
    assert codes(valid_invoice(), REAL_TEXT) == []


# One space joins the columns, but a cut-short or brand-only name still
# fails: no printing of it both starts and ends at an edge.
@pytest.mark.parametrize(
    "over",
    [
        {"vendor_name": "Acme"},
        {"vendor_name": "Acme Industries"},
        {"vendor_name": "Industries Pvt Ltd"},
        {"customer_name": "Beta Traders"},
        {"customer_name": "Traders LLP"},
        {"project": "Tower B"},
        {"project": "B Phase 2"},
    ],
)
def test_real_layout_cut_name_fails(over):
    assert "name_not_printed" in codes(valid_invoice(**over), REAL_TEXT)


# The title before the vendor name on its line (benchmark MFG-INV-049,
# TECH-INV-016), and the name nowhere else with both edges.
@pytest.mark.parametrize("title", ["Tax Invoice", "Tax Invoice / Bill"])
def test_title_before_the_vendor_name(title):
    text = REAL_TEXT.replace(
        "Acme Industries Pvt Ltd TAX INVOICE",
        f"{title} Acme Industries Pvt Ltd",
    )
    assert text != REAL_TEXT
    assert codes(valid_invoice(), text) == []
    for cut in ("Industries Pvt Ltd", "Acme Industries", "Acme"):
        assert "name_not_printed" in codes(valid_invoice(vendor_name=cut), text)


# Ruling 15: one printing must have both edges. A short form printed again
# with a line end or punctuation after it does not make the name whole.
@pytest.mark.parametrize(
    "old,new,over",
    [
        (
            "For Acme Industries Pvt Ltd",
            "For Acme Industries\nPvt Ltd",
            {"vendor_name": "Acme Industries"},
        ),
        (
            "Authorised Signatory",
            "Thank you for your business with Acme Industries.",
            {"vendor_name": "Acme Industries"},
        ),
        (
            "Authorised Signatory",
            "Deliver to Beta Traders, Surat",
            {"customer_name": "Beta Traders"},
        ),
    ],
)
def test_short_name_printed_again_elsewhere_fails(old, new, over):
    text = REAL_TEXT.replace(old, new)
    assert text != REAL_TEXT
    assert "name_not_printed" in codes(valid_invoice(**over), text)
    assert codes(valid_invoice(), text) == []


# Ruling 16: "&" is punctuation, but a name cut before "& Co." or "& Sons"
# (or "and Sons") is not whole. A name with "&" inside it still is.
@pytest.mark.parametrize(
    "printed_as,cut",
    [
        ("Beta Traders & Co.", "Beta Traders"),
        ("Sharma & Sons", "Sharma"),
        ("Sharma and Sons", "Sharma"),
        ("M & M Engineering", None),
    ],
)
def test_name_cut_before_a_connector_fails(printed_as, cut):
    text = REAL_TEXT.replace("Beta Traders LLP", printed_as)
    assert text != REAL_TEXT
    assert codes(valid_invoice(customer_name=printed_as), text) == []
    if cut:
        got = valid_invoice(customer_name=cut)
        assert "name_not_printed" in codes(got, text)


def test_real_layout_swapped_parties_fail():
    got = valid_invoice(
        vendor_name="Beta Traders LLP", customer_name="Acme Industries Pvt Ltd"
    )
    assert "party_anchor" in codes(got, REAL_TEXT)


def test_real_layout_wrong_date_and_reference_fail():
    got = valid_invoice(invoice_date="2026-01-06")
    assert "date_not_printed" in codes(got, REAL_TEXT)
    got = valid_invoice(work_authorization_reference="55")
    assert "identifier_token" in codes(got, REAL_TEXT)


# A narrow description column: a word a line, over more than 3 text lines.
def test_description_wrapped_a_word_a_line():
    text = REAL_TEXT.replace(
        "\nassembly\n", "\nassembly\nwith\nmounting\nkit\n"
    )
    full = lines_with(0, description="Widget assembly with mounting kit")
    assert codes(valid_invoice(line_items=full), text) == []
    cut = lines_with(0, description="Widget assembly with mounting")
    assert "line_row_mismatch" in codes(valid_invoice(line_items=cut), text)


# The same description on several lines is in order (MFG-INV-017); a first
# line that is not the first printed is not.
def test_line_order_with_a_repeated_description():
    rows = (
        "1 Widget assembly 8471 10 Nos 100.00 1,000.00\n"
        "2 Gadget service 998314 2.5 Hrs 1,000.20 2,500.50\n"
        "3 Widget assembly 8471 10 Nos 100.00 1,000.00"
    )
    text = TEXT.replace(rows[: rows.index("\n3")], rows)
    lines = valid_invoice()["line_items"]
    assert "line_order" not in codes(
        valid_invoice(line_items=[*lines, lines[0]]), text
    )
    assert "line_order" in codes(
        valid_invoice(line_items=[lines[1], lines[0], lines[0]]), text
    )
    # The k-th line with a description sits at its k-th printing: the second
    # "Widget assembly" is printed after the gadget, not before it.
    assert "line_order" in codes(
        valid_invoice(line_items=[lines[0], lines[0], lines[1]]), text
    )


# A row that ends in its rate column ("... 2,500.50 18%"), with no serial
# (a freight line, MFG-INV-027), closes the row above it.
def test_row_ending_in_a_rate_column_closes_the_row_above():
    text = TEXT.replace(
        "2 Gadget service 998314 2.5 Hrs 1,000.20 2,500.50",
        "Gadget service 998314 2.5 Hrs 1,000.20 2,500.50 18%",
    )
    assert text != TEXT
    assert codes(valid_invoice(), text) == []


def test_retry_note_is_neutral():
    note = retry_note([GateFailure("tax_parts", "tax_amount: re-copy", False)])
    assert "do not correct the invoice" in note and "add up" not in note.lower()


def test_retry_note_empty_for_stops():
    assert retry_note([GateFailure("no_line_items", "no lines", False)]) == ""
    assert retry_note([]) == ""
