"""The extractor's Inkling path, behind EXTRACTION_MODEL (default Gemini Pro)."""

from __future__ import annotations

import pytest

from invoice_processing import confidence, extraction_gate, inkling
from invoice_processing.llm_guard import LlmUnavailable
from invoice_processing.shared_libraries.acting import (
    general_invoice_agent as gia,
)

FAIL = extraction_gate.GateFailure(
    "not_printed", "vendor_name not printed", False
)
STOP = extraction_gate.GateFailure("gstin_checksum", "bad GSTIN", True)


def _read(**over) -> dict:
    """An Inkling reply: missing top-level keys None, a line missing its
    optional keys (absent, not None), as inkling.extract returns them."""
    inv = dict.fromkeys(gia.InvoiceExtraction.model_fields)
    inv.update(
        invoice_number="INV-1",
        vendor_name="Acme",
        currency="INR",
        invoice_total_ex_tax=100.0,
        tax_amount=18.0,
        invoice_total_inc_tax=118.0,
        line_items=[{"description": "Widget", "amount_ex_tax": 100.0}],
    )
    return inv | over


def _classification(method: str = "pdfplumber", content: str = "X") -> dict:
    return {
        "files": {
            "inv.pdf": {"type": "pdf", "extraction_method": method},
            "invoice_sources": [
                {"path": "inv.pdf", "full_path": "inv.pdf", "content": content}
            ],
            "waf_sources": [],
        },
        "summary": {"invoice_count": 1, "document_type": "tax_invoice"},
    }


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(gia._gcp_config, "EXTRACTION_MODEL", "inkling")
    monkeypatch.setattr(confidence, "ocr_page_text", lambda _p: [])

    def no_pro(*a, **k):
        raise AssertionError("Gemini Pro must not be called")

    monkeypatch.setattr(gia, "call_gemini_with_pdf", no_pro)

    def go(classification=None) -> dict:
        return gia.ExtractorAgent().run(
            tmp_path, tmp_path, classification or _classification()
        )

    return go


def _replies(monkeypatch, *replies):
    """inkling.extract returns (or raises) these in turn; records each call."""
    calls = []

    def fake(pdf, text, note=""):
        calls.append({"text": text, "note": note})
        r = replies[len(calls) - 1]
        if isinstance(r, Exception):
            raise r
        return r, {"model": inkling.MODEL, "cost_usd": 0.001, "tokens": 10}

    monkeypatch.setattr(inkling, "extract", fake)
    return calls


def _gate(monkeypatch, *verdicts):
    seen = []

    def fake(got, text, read_by):
        seen.append(read_by)
        return list(verdicts[len(seen) - 1])

    monkeypatch.setattr(extraction_gate, "check", fake)
    return seen


def test_gemini_setting_never_calls_inkling(monkeypatch, tmp_path):
    monkeypatch.delenv("EXTRACTION_MODEL", raising=False)
    assert gia._GCPConfig().EXTRACTION_MODEL == "gemini"
    monkeypatch.setattr(gia._gcp_config, "EXTRACTION_MODEL", "gemini")
    monkeypatch.setattr(confidence, "ocr_page_text", lambda _p: [])

    def boom(*a, **k):
        raise AssertionError("Inkling must not be called")

    monkeypatch.setattr(inkling, "extract", boom)
    monkeypatch.setattr(
        gia,
        "call_gemini_with_pdf",
        lambda pdf, prompt, model, schema: (
            schema(**_read(line_items=[{"description": "W"}])),
            0,
        ),
    )
    out = gia.ExtractorAgent().run(tmp_path, tmp_path, _classification())
    assert out["extraction_failed"] is False
    assert "_gate" not in out["invoice"]


def test_passing_reply_skips_pro_and_records_gate(monkeypatch, run):
    _replies(monkeypatch, _read())
    _gate(monkeypatch, [])
    before = gia._get_metrics()["total_cost_usd"]
    out = run()
    inv = out["invoice"]
    assert out["extraction_failed"] is False
    assert inv["_gate"]["passed"] and inv["_gate"]["model"] == inkling.MODEL
    assert inv["_gate"]["retried"] is False
    assert inv["_gate"]["cost_usd"] == pytest.approx(0.001)
    assert gia._get_metrics()["total_cost_usd"] - before == pytest.approx(0.001)


def test_failed_check_retries_once_then_reviews(monkeypatch, run):
    calls = _replies(monkeypatch, _read(), _read())
    _gate(monkeypatch, [FAIL], [FAIL])
    inv = run()["invoice"]
    assert len(calls) == 2
    assert calls[1]["note"] == extraction_gate.retry_note([FAIL])
    assert not inv["_gate"]["passed"] and inv["_routing"] == "REVIEW"
    assert inv["_gate"]["retried"] is True
    assert inv["_gate"]["failures"] == [
        {
            "code": "not_printed",
            "message": "vendor_name not printed",
            "certain": False,
        }
    ]
    assert inv["_gate"]["cost_usd"] == pytest.approx(0.002)


def test_a_stop_is_not_retried(monkeypatch, run):
    calls = _replies(monkeypatch, _read())
    _gate(monkeypatch, [FAIL, STOP])
    inv = run()["invoice"]
    assert len(calls) == 1
    assert inv["_gate"]["retried"] is False
    assert inv["_routing"] == "REVIEW"


def test_a_clean_retry_passes(monkeypatch, run):
    _replies(monkeypatch, _read(), _read())
    _gate(monkeypatch, [FAIL], [])
    inv = run()["invoice"]
    assert inv["_gate"]["passed"] and inv["_gate"]["retried"]


def test_unusable_reply_is_suspect_not_extraction_failure(monkeypatch, run):
    calls = _replies(
        monkeypatch,
        inkling.InklingReplyError("not JSON"),
        inkling.InklingReplyError("not JSON"),
    )
    out = run()
    inv = out["invoice"]
    assert len(calls) == 2  # an unusable reply is not a stop: retried
    assert out["extraction_failed"] is False
    assert inv["_gate"]["failures"][0]["code"] == "unreadable_reply"
    assert inv["_gate"]["failures"][0]["certain"] is False
    assert inv["_routing"] == "REVIEW"


def test_unusable_retry_keeps_the_first_read(monkeypatch, run):
    _replies(monkeypatch, _read(), inkling.InklingReplyError("not JSON"))
    _gate(monkeypatch, [FAIL])
    inv = run()["invoice"]
    assert inv["invoice_number"] == "INV-1"
    assert [f["code"] for f in inv["_gate"]["failures"]] == [
        "not_printed",
        "unreadable_reply",
    ]


def test_outage_propagates(monkeypatch, run):
    _replies(monkeypatch, LlmUnavailable("router 503"))
    with pytest.raises(LlmUnavailable):
        run()


def test_text_comes_from_classification(monkeypatch, run):
    calls = _replies(monkeypatch, _read())
    seen = _gate(monkeypatch, [])
    inv = run(_classification(method="vision", content="X"))["invoice"]
    assert calls[0]["text"] == "X"
    assert seen == ["vision"]
    assert inv["_gate"]["read_by"] == "vision"


def test_a_line_missing_optional_keys_runs_through_cleanup(monkeypatch, run):
    """Inkling leaves omitted line keys absent; nothing downstream of the
    extractor may index them directly."""
    lines = [
        {"description": "Widget"},
        {"description": "Freight", "amount_ex_tax": 10.0},
    ]
    _replies(
        monkeypatch,
        _read(line_items=lines, subtotal=100.0, invoice_total_ex_tax=100.0),
    )
    _gate(monkeypatch, [])
    out = run()
    assert out["extraction_failed"] is False
    assert out["invoice"]["line_items"][0] == {"description": "Widget"}
    assert gia._itemized(out["invoice"])[0] is False


@pytest.mark.parametrize("where", ["gate", "cleanup", "evidence"])
def test_a_crash_after_the_reply_is_suspect_not_a_bad_document(
    monkeypatch, run, where
):
    """A bug of ours after Inkling replied must not read as "not a valid Tax
    Invoice": the placeholder carries a doubted gate, so it is set aside."""

    def boom(*a, **k):
        raise RuntimeError("our bug")

    _replies(monkeypatch, _read())
    if where == "gate":
        monkeypatch.setattr(extraction_gate, "check", boom)
    else:
        _gate(monkeypatch, [])
        target = (
            (gia, "clean_extraction")
            if where == "cleanup"
            else (
                confidence,
                "build_evidence",
            )
        )
        monkeypatch.setattr(*target, boom)
    out = run()
    assert out["extraction_failed"] is True
    fails = out["invoice"]["_gate"]["failures"]
    assert [f["code"] for f in fails] == ["pipeline_error"]
    assert fails[0]["certain"] is False
    # Tenants see this finding: no raw exception text.
    assert "our bug" not in fails[0]["message"]


def test_gemini_crash_carries_no_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(gia._gcp_config, "EXTRACTION_MODEL", "gemini")

    def boom(*a, **k):
        raise RuntimeError("bad pdf")

    monkeypatch.setattr(gia, "call_gemini_with_pdf", boom)
    out = gia.ExtractorAgent().run(tmp_path, tmp_path, _classification())
    assert out["extraction_failed"] is True
    assert "_gate" not in out["invoice"]


def test_extraction_model_setting_ignores_case_and_spaces(monkeypatch):
    monkeypatch.setenv("EXTRACTION_MODEL", " Inkling \n")
    assert gia._GCPConfig().EXTRACTION_MODEL == "inkling"
    assert gia._extraction_model() == "inkling"  # as _ensure_gcp_initialized
