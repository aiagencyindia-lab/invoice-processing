"""Invoice extraction by Inkling over the Hugging Face router.

Ported from `benchmark/experiments/hf_model.py`. The model gets the page images
and the invoice's text, and returns one JSON object shaped like
`InvoiceExtraction`. Copying from the text, not computing, is what lets
`extraction_gate` tell a misread from a correct one afterwards.

Router trouble (401/402/403/404/429/5xx, timeouts, no connection) is `LlmUnavailable`:
the service, not the document. A reply we cannot use (not one JSON object, wrong
shape, 413 too-large, any other 4xx) is `InklingReplyError`.
"""

from __future__ import annotations

import base64
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path

import httpx
import pypdfium2
from pydantic import ValidationError

from invoice_processing.llm_guard import LlmUnavailable

URL = "https://router.huggingface.co/v1/chat/completions"
# Chosen in docs/superpowers/specs/2026-12-08-inkling-results.md.
MODEL = os.environ.get("INKLING_MODEL", "thinkingmachines/Inkling-2-Mini")
SCALE = 3.0
# The worker's queue lease is 600 s (worker/queue.py) and is never extended.
# One request may take DEADLINE_S; one extract() call, attempts and backoff
# included, at most BUDGET_S. The extractor's read + gate retry is then at most
# 2 x 150 = 300 s, leaving the other half of the lease for classification
# (Vision, Flash), the work-authorization read and validation.
DEADLINE_S = 120
BUDGET_S = 150

# 403/404: no permission, a gated or misspelt INKLING_MODEL. Every call would
# fail alike: misconfiguration to surface, not an invoice to set aside.
_OUTAGE = (401, 402, 403, 404, 429, 500, 502, 503, 504)
_RETRY = (429, 500, 502, 503, 504)
_sleep = time.sleep  # tests patch this
_clock = time.monotonic  # and this


class InklingReplyError(ValueError):
    """The reply cannot be used: not one JSON object, wrong shape, or refused."""


PROMPT = """You are reading an Indian GST tax invoice. Its pages are attached
as images, and its text (from the PDF's own text layer, or OCR for a scan)
follows below. Copy identifiers and amounts from that text where it has them:
a PDF's own text layer is exact, the images are not. OCR of a scan can confuse
look-alike characters (1 and I, 0 and O, 5 and S, 8 and B, 2 and Z); there, where
the image and the text differ on a character of an identifier (a GSTIN, an
invoice or PO number), copy the character the image shows.
Return ONLY one JSON object, no prose, with these keys (null for anything not
on the invoice):
  invoice_number, invoice_date, due_date, po_number,
  work_authorization_reference, project,
  vendor_name, vendor_address, vendor_tax_id,
  customer_name, customer_tax_id, place_of_supply,
  currency, payment_terms, service_period_start, service_period_end,
  bank_account_name, bank_account_number, bank_code, bank_iban,
  subtotal, discount, round_off,
  invoice_total_ex_tax, tax_amount, invoice_total_inc_tax,
  cgst_amount, sgst_amount, igst_amount,
  document_type, invoice_count,
  "other_charges": [{"description", "amount", "tax_rate"}],
  "tax_breakdown": [{"rate", "taxable_base", "tax_amount"}],
  "line_items": [{"description", "quantity", "unit", "unit_price",
                  "amount_ex_tax", "hsn_sac", "tax_rate", "line_discount",
                  "line_discount_pct"}]
- Copy identifiers (invoice number, PO number, work authorization reference,
  GSTINs, bank details) exactly as printed.
- Dates as YYYY-MM-DD. Amounts as plain numbers in rupees, no commas; keep the
  sign (a round-off printed as -0.40 is -0.40). Rates as fractions (18% is 0.18).
- subtotal = the total before discount, as printed. discount = any discount,
  as the positive sum taken off: a discount printed as "Less: Discount - 1,250.00"
  is 1250.00 (only round_off keeps its printed sign).
- invoice_total_ex_tax = taxable value plus any freight/other charges, before GST.
- tax_amount = total GST (CGST + SGST + IGST).
- invoice_total_inc_tax = the grand total payable.
- customer_name = the buyer (bill-to) legal name; vendor_name = the seller.
- work_authorization_reference = only a value labelled Work Authorization (or
  Work Order, WA, WO). The buyer's own order or requisition reference (such as
  "Order Ref. (yours)") is not one: if nothing is so labelled, null.
- line_item amount_ex_tax = the line's taxable value before GST. line_discount
  is a sum of money, line_discount_pct a percentage as a fraction; fill
  whichever the invoice prints.
- Freight, packing, insurance and other charges go in "other_charges", never in
  "line_items". Discounts, round-off and tax rows are NOT line items either,
  even when they sit inside the item table. If the invoice has no itemized
  table (only a lump sum), return "line_items": [].
- invoice_count = how many separate invoices this file contains.
- document_type = what the document calls itself, one of: "tax_invoice",
  "proforma_invoice", "quotation", "credit_note", "debit_note",
  "delivery_challan", "purchase_order", "other". Go by its printed title.
- Never correct the invoice. If its GSTIN looks invalid or its numbers do not
  add up, report exactly what is printed: catching those errors is the point."""

_PDFIUM = threading.Lock()  # pdfium is not thread-safe: it aborts the process


def page_images(pdf: Path, scale: float = SCALE) -> list[str]:
    with _PDFIUM:
        return _render(pdf, scale)


def _render(pdf: Path, scale: float) -> list[str]:
    doc = pypdfium2.PdfDocument(str(pdf))
    out = []
    for page in doc:
        buf = io.BytesIO()
        page.render(scale=scale).to_pil().convert("RGB").save(
            buf, "JPEG", quality=85
        )
        out.append(
            "data:image/jpeg;base64,"
            + base64.b64encode(buf.getvalue()).decode()
        )
    return out


def _client() -> httpx.Client:
    return httpx.Client(timeout=120)


def _post(body: dict, token: str, timeout: float) -> httpx.Response:
    """httpx's timeout is per read, and a router that trickles bytes never
    trips it. Bound the whole call; an abandoned request is left to finish."""

    def send() -> httpx.Response:
        with _client() as c:
            return c.post(
                URL, json=body, headers={"Authorization": f"Bearer {token}"}
            )

    one = ThreadPoolExecutor(1)
    try:
        return one.submit(send).result(timeout=timeout)
    except (FuturesTimeout, httpx.TransportError):  # TimeoutException included
        # from None: the exception text may carry request details
        raise LlmUnavailable(
            "Inkling router unreachable or timed out"
        ) from None
    finally:
        one.shutdown(wait=False)


def _parse(content: str) -> dict:
    start = content.find("{")  # skips ```json fences and prose
    bracket = content.find("[")
    if 0 <= bracket < start:  # a top-level list is not one object
        raise InklingReplyError("reply is a list, not one JSON object")
    if start < 0:
        raise InklingReplyError(f"no JSON object in reply: {content[:200]!r}")
    try:  # raw_decode stops at the first object: replies carry trailing text
        got = json.JSONDecoder().raw_decode(content[start:])[0]
    except ValueError:
        raise InklingReplyError("reply is not valid JSON") from None
    lines = got.get("line_items") or [] if isinstance(got, dict) else None
    if not isinstance(got, dict) or not (
        isinstance(lines, list) and all(isinstance(x, dict) for x in lines)
    ):
        raise InklingReplyError("reply has the wrong shape")
    return got


def _stringify(d: dict, model) -> None:
    """Models emit 123 for an invoice number or 8471 for an HSN; pydantic will
    not coerce a number into a str field, so do it for the str fields only."""
    for k, f in model.model_fields.items():
        if "str" in str(f.annotation) and type(d.get(k)) in (int, float):
            d[k] = str(d[k])


def extract(pdf: Path, text: str, note: str = "") -> tuple[dict, dict]:
    """Read one invoice. `note` is the gate's neutral retry wording, if any."""
    # Function-level: general_invoice_agent will import this module.

    from invoice_processing.shared_libraries.acting.general_invoice_agent import (  # noqa: PLC0415
        InvoiceExtraction,
        InvoiceLineItem,
        OtherCharge,
        TaxBreakdownLine,
    )

    token = os.environ.get("HF_TOKEN")
    if not token:
        raise LlmUnavailable("HF_TOKEN is not set")
    prompt = PROMPT + note  # retry_note carries its own head and separator
    content = [
        {"type": "text", "text": prompt + "\n\nINVOICE TEXT:\n" + text}
    ] + [
        {"type": "image_url", "image_url": {"url": u}} for u in page_images(pdf)
    ]
    body = {
        "model": MODEL,
        "messages": [{"role": "user", "content": content}],
        "stream": False,
    }
    start = _clock()
    for attempt in range(4):
        left = BUDGET_S - (_clock() - start)
        r = _post(body, token, min(DEADLINE_S, left))
        wait = 5 * 2**attempt
        if (
            r.status_code not in _RETRY
            or attempt == 3
            or _clock() - start + wait >= BUDGET_S
        ):
            break
        _sleep(wait)
    if r.status_code in _OUTAGE:
        raise LlmUnavailable(f"Inkling router returned HTTP {r.status_code}")
    if (
        r.status_code >= 400
    ):  # 413 too large, or any other refusal of this request
        raise InklingReplyError(f"Inkling router returned HTTP {r.status_code}")
    try:
        d = r.json()
        reply = d["choices"][0]["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError):
        raise InklingReplyError("router reply has no message content") from None
    got = _parse(reply)
    try:
        _stringify(got, InvoiceExtraction)
        for key, model in (
            ("line_items", InvoiceLineItem),
            ("other_charges", OtherCharge),
            ("tax_breakdown", TaxBreakdownLine),
        ):
            for row in got.get(key) if isinstance(got.get(key), list) else []:
                if isinstance(row, dict):
                    _stringify(row, model)
        if any(
            isinstance(r, dict) and r.get("description") is None
            for r in got.get("line_items") or []
        ):
            for r in got["line_items"]:
                if r.get("description") is None:
                    r["description"] = ""
        m = InvoiceExtraction.model_validate(got)
        # A key the reply left out is unknown, not the schema's default
        # (AUD, "UNKNOWN", 0.0): the gate skips zero amounts.
        inv = m.model_dump(exclude_unset=True)
        for k in InvoiceExtraction.model_fields:
            inv.setdefault(k, None)
    except ValidationError as e:
        raise InklingReplyError(
            f"reply fails the invoice schema: {e}"
        ) from None
    inv["invoice_count"] = got.get("invoice_count")
    u = d.get("usage") or {}
    return inv, {
        "model": MODEL,
        "cost_usd": u.get("cost") or 0.0,
        "tokens": u.get("total_tokens") or 0,
    }
