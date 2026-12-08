from invoice_processing.extraction_gate import (
    GateFailure,
    check,
    flat,
    printed,
    retry_note,
)

GOOD_GSTIN = "27AAPFU0939F1ZV"  # checksum-valid
BAD_GSTIN = "27AAAAA0000A1Z0"  # fails the checksum


def valid_invoice(**over):
    got = {
        "document_type": "tax_invoice",
        "invoice_number": "INV-2041",
        "po_number": "PO-7788",
        "vendor_tax_id": GOOD_GSTIN,
        "customer_tax_id": None,
        "line_items": [
            {"description": "Widget", "amount_ex_tax": 1000.0},
            {"description": "Gadget", "amount_ex_tax": 2500.5},
        ],
        "other_charges": [],
        "discount": 0,
        "round_off": 0,
        "invoice_total_ex_tax": 3500.5,
        "cgst_amount": 315.05,
        "sgst_amount": 315.05,
        "igst_amount": 0,
        "tax_amount": 630.1,
        "invoice_total_inc_tax": 4130.6,
        "invoice_count": 1,
    }
    return got | over


def text_with(got):
    vals = [
        got["invoice_number"],
        got["po_number"],
        got["vendor_tax_id"],
        got["customer_tax_id"],
        *(ln["amount_ex_tax"] for ln in got["line_items"]),
        got["cgst_amount"],
        got["sgst_amount"],
        got["invoice_total_inc_tax"],
    ]
    return "Tax Invoice " + " ".join(
        f"{v:,}" if isinstance(v, float) else str(v) for v in vals if v
    )


def test_text_layer_bad_gstin_is_certain():
    got = valid_invoice(vendor_tax_id=BAD_GSTIN)
    fs = check(got, text_with(got), read_by="pdfplumber")
    assert any(f.code == "gstin_checksum" and f.certain for f in fs)


def test_ocr_bad_gstin_is_suspect():
    got = valid_invoice(vendor_tax_id=BAD_GSTIN)
    for read_by in ("vision", "gemini"):
        fs = check(got, text_with(got), read_by=read_by)
        assert fs and all(not f.certain for f in fs)


def test_value_not_printed_is_suspect():
    got = valid_invoice(po_number="PO-9999")
    text = text_with(valid_invoice())
    fs = check(got, text, "pdfplumber")
    assert [f.code for f in fs] == ["not_printed"] and not fs[0].certain


def test_amount_with_spaces_not_glued():
    assert printed(4897.80, flat("Total 4,897.80 18%"), amount=True)


def test_clean_invoice_has_no_failures():
    assert (
        check(valid_invoice(), text_with(valid_invoice()), "pdfplumber") == []
    )


def test_stops():
    text = text_with(valid_invoice())
    cases = [
        (valid_invoice(document_type="quotation"), "not_tax_invoice"),
        (valid_invoice(invoice_count=2), "more_than_one_invoice"),
        (valid_invoice(line_items=[]), "no_line_items"),
    ]
    for got, code in cases:
        assert code in [f.code for f in check(got, text, "pdfplumber")]


def test_arithmetic_failures():
    got = valid_invoice(tax_amount=700.0, invoice_total_inc_tax=4200.6)
    codes = [f.code for f in check(got, text_with(got), "pdfplumber")]
    assert "tax_parts" in codes
    got = valid_invoice(
        line_items=[{"description": "Widget", "amount_ex_tax": 1000.0}]
    )
    assert "lines_subtotal" in [
        f.code for f in check(got, text_with(got), "pdfplumber")
    ]


def test_other_charges_reconcile_lines():
    got = valid_invoice(
        other_charges=[{"description": "Freight", "amount": 100.0}],
        invoice_total_ex_tax=3600.5,
        tax_amount=630.1,
        invoice_total_inc_tax=4230.6,
    )
    assert check(got, text_with(got), "pdfplumber") == []


def test_retry_note_is_neutral():
    note = retry_note([GateFailure("tax_parts", "tax_amount: re-copy", False)])
    assert "do not correct the invoice" in note and "add up" not in note.lower()


def test_retry_note_empty_for_stops():
    assert retry_note([GateFailure("no_line_items", "no lines", False)]) == ""
    assert retry_note([]) == ""
