"""Code checks on a cheap model's invoice reading, before it is trusted.

Two outcomes per failure: `certain` (the invoice itself is wrong, e.g. a GSTIN
printed in the text layer that fails its checksum) or suspect (the model may
have misread: send it back, or on to a stronger reader). Stops are never
retried: a retry only teaches the model to hide them.

`got` uses InvoiceExtraction keys (plus `invoice_count`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from invoice_processing import tax_ids

IDENT_KEYS = (
    "invoice_number",
    "po_number",
    "work_authorization_reference",
    "vendor_tax_id",
    "customer_tax_id",
)
# tax_amount and invoice_total_ex_tax are often sums, not printed figures;
# the arithmetic checks cover them.
AMOUNT_KEYS = (
    "invoice_total_inc_tax",
    "cgst_amount",
    "sgst_amount",
    "igst_amount",
)
STOP_CODES = {
    "not_tax_invoice",
    "more_than_one_invoice",
    "no_line_items",
    "gstin_checksum",
}


@dataclass(frozen=True)
class GateFailure:
    code: str
    message: str
    certain: bool


def _num(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    digits = re.sub(r"[^\d.]", "", str(value))
    try:
        return float(digits)
    except ValueError:
        return None


def _amt(d: dict, k: str) -> float:
    return _num(d.get(k)) or 0.0


def flat(text: str) -> str:
    # Keep spaces between tokens: "4,897.80 18%" must not become "4897.8018%".
    return re.sub(r"[,₹]", "", text).upper()


def printed(value, flat_text: str, amount: bool) -> bool:
    """Is this value literally in the invoice text? A cheap model asked to
    make an invoice add up invents the number that would; it cannot invent
    one that is printed."""
    if not amount:
        return re.sub(r"\s", "", str(value)).upper() in re.sub(
            r"\s", "", flat_text
        )
    a = _num(value)
    if a is None:
        return False
    forms = {f"{a:.2f}", f"{a:.1f}"} | ({str(int(a))} if a == int(a) else set())
    return any(
        re.search(rf"(?<![\d.]){re.escape(f)}(?!\d)", flat_text) for f in forms
    )


def check(got: dict, text: str, read_by: str) -> list[GateFailure]:
    """Stops first, then what a reader can verify without ground truth: every
    value printed in the text, and the invoice's own arithmetic."""
    out: list[GateFailure] = []
    ft = flat(text)
    lines = got.get("line_items") or []

    if got.get("document_type") != "tax_invoice":
        out.append(
            GateFailure(
                "not_tax_invoice",
                f"document type is {got.get('document_type')!r}",
                False,
            )
        )
    if (_num(got.get("invoice_count")) or 1) > 1:
        out.append(
            GateFailure(
                "more_than_one_invoice",
                "more than one invoice in the file",
                False,
            )
        )
    if not lines:
        out.append(GateFailure("no_line_items", "no line items", False))
    for k in ("vendor_tax_id", "customer_tax_id"):
        v = got.get(k)
        if (
            v
            and printed(v, ft, False)
            and not tax_ids.validate_gstin(str(v))[0]
        ):
            out.append(
                GateFailure(
                    "gstin_checksum",
                    f"{k} as printed fails the GSTIN check",
                    read_by == "pdfplumber",
                )
            )

    def not_printed(label: str, value) -> None:
        out.append(
            GateFailure(
                "not_printed",
                f"{label} {value!r}: copy it exactly as printed",
                False,
            )
        )

    for k in IDENT_KEYS:
        if got.get(k) and not printed(got[k], ft, False):
            not_printed(k, got[k])
    for k in AMOUNT_KEYS:
        if _amt(got, k) and not printed(got[k], ft, True):
            not_printed(k, got[k])
    for i, ln in enumerate(lines, 1):
        if _amt(ln, "amount_ex_tax") and not printed(
            ln["amount_ex_tax"], ft, True
        ):
            not_printed(f"line {i} amount_ex_tax", ln["amount_ex_tax"])

    parts = sum(
        _amt(got, k) for k in ("cgst_amount", "sgst_amount", "igst_amount")
    )
    tax = _amt(got, "tax_amount")
    if abs(parts - tax) > 1:
        out.append(
            GateFailure(
                "tax_parts",
                "cgst_amount, sgst_amount, igst_amount and tax_amount: re-copy each as printed",
                False,
            )
        )
    ex, inc = (
        _amt(got, "invoice_total_ex_tax"),
        _amt(got, "invoice_total_inc_tax"),
    )
    if abs(ex + tax + _amt(got, "round_off") - inc) > 1.5:
        out.append(
            GateFailure(
                "total_parts",
                "invoice_total_ex_tax, tax_amount, round_off and invoice_total_inc_tax: re-copy each as printed",
                False,
            )
        )
    line_sum = sum(_amt(ln, "amount_ex_tax") for ln in lines)
    base = ex - sum(_amt(c, "amount") for c in got.get("other_charges") or [])
    if (
        min(abs(line_sum - base), abs(line_sum - base - _amt(got, "discount")))
        > 1
    ):
        out.append(
            GateFailure(
                "lines_subtotal",
                "line_items and invoice_total_ex_tax: re-check whether a non-item row (freight, charges, tax) was listed as a line, or an item row was missed",
                False,
            )
        )
    return out


def retry_note(failures: list[GateFailure]) -> str:
    """Neutral retry text: names the spots to re-copy, never hints that numbers
    should reconcile (that teaches the model to fix planted errors). Stops are
    not retried, so they yield no note."""
    msgs = [f.message for f in failures if f.code not in STOP_CODES]
    if not msgs:
        return ""
    return (
        "\n\nA previous reading of this invoice may have copied something wrongly. "
        "Re-read these spots and copy exactly what is printed. If the invoice "
        "itself prints it that way, keep it: do not correct the invoice.\n- "
        + "\n- ".join(msgs)
    )
