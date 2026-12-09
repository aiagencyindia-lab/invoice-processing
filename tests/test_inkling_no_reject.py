"""A doubtful Inkling read is set aside for a person, never rejected.

A rejection sends the vendor a letter built from the values we read. When the
extraction gate doubts those values, the letter could quote a misread amount or
blame the vendor for our own reading -- so the invoice goes to a person
instead. Only step 1's classification outcomes (not a tax invoice, more than
one invoice) still reject: they come from classification, not from Inkling.
"""

import json
from pathlib import Path

import pytest

from invoice_processing import case_projection
from invoice_processing.shared_libraries.acting import (
    general_invoice_agent as gia,
)

SUSPECT = {
    "model": "thinkingmachines/Inkling-2-Mini",
    "passed": False,
    "failures": [
        {
            "code": "not_printed",
            "message": "total 1180 is not printed",
            "certain": False,
        }
    ],
    "retried": True,
    "read_by": "vision",
    "cost_usd": 0.001,
}
CERTAIN = {
    **SUSPECT,
    "failures": [
        {
            "code": "gstin_checksum",
            "message": "GSTIN fails checksum",
            "certain": True,
        }
    ],
}
PASSED = {**SUSPECT, "passed": True, "failures": []}

INVOICE = {
    "invoice_number": "INV-1",
    "invoice_date": "2026-05-25",
    "vendor_name": "Cloudhaven Infra Services Pvt Ltd",
    "vendor_tax_id": "29ZOICE4828P1ZD",
    "customer_name": "Zentrix Cloudworks Private Limited",
    "line_items": [],
}


class _Stub:
    def __init__(self, *args, **kwargs):
        pass


def _failing(step, outcome=None):
    entry = {
        "step": step,
        "rule": f"rule {step}",
        "passed": False,
        "evidence": f"step {step} failed",
        "rejection_template": f"template {step}",
    }
    if outcome:
        entry["outcome"] = outcome
    return entry


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Run the pipeline with a stubbed extraction and per-phase verdicts.
    Returns (result, phases that ran)."""
    settings = gia.DEFAULT_CONFIG.copy()
    settings.update(
        organization_names=["Zentrix Cloudworks Private Limited"],
        require_work_authorization=False,
    )
    monkeypatch.setitem(gia._config_store, "CONFIG", settings)

    def go(invoice, rejects=None, extraction_extra=None, real_phase1=False):
        rejects = rejects or {}
        ran = []

        class Classifier(_Stub):
            def run(self, *a):
                return {"files": {}, "summary": {"invoice_count": 1}}

        class Extractor(_Stub):
            def run(self, *a):
                return {
                    "invoice": invoice,
                    "extraction_failed": False,
                    "invoice_count": 1,
                    "document_type": "tax_invoice",
                    **(extraction_extra or {}),
                }

        def phase(n, ok):
            class Phase(_Stub):
                def run(self, output_folder, *a):
                    ran.append(f"phase{n}")
                    failed = rejects.get(n)
                    out = {
                        "phase": n,
                        "validations": failed or [],
                        "decision": "REJECT" if failed else ok,
                        "rejection_template": failed[0]["rejection_template"]
                        if failed
                        else None,
                    }
                    (output_folder / f"phase{n}.json").write_text(
                        json.dumps(out)
                    )
                    return out

            return Phase

        class Phase1(gia.Phase1ValidatorAgent):
            def run(self, *a):
                ran.append("phase1")
                return super().run(*a)

        class Transformer(_Stub):
            def run(self, *a):
                return {"line_items_mapped": []}

        monkeypatch.setattr(gia, "ClassifierAgent", Classifier)
        monkeypatch.setattr(gia, "ExtractorAgent", Extractor)
        monkeypatch.setattr(
            gia,
            "Phase1ValidatorAgent",
            Phase1 if real_phase1 else phase(1, "CONTINUE"),
        )
        monkeypatch.setattr(gia, "Phase2ValidatorAgent", phase(2, "CONTINUE"))
        monkeypatch.setattr(gia, "Phase3ValidatorAgent", phase(3, "CONTINUE"))
        monkeypatch.setattr(gia, "Phase4ValidatorAgent", phase(4, "ACCEPT"))
        monkeypatch.setattr(gia, "TransformerAgent", Transformer)
        return gia._run_pipeline(tmp_path, tmp_path, 0.0), ran

    return go


def _decision(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "08_decision.json").read_text())


def _audit(tmp_path: Path) -> str:
    log = json.loads((tmp_path / "09_audit_log.json").read_text())
    return log["processing_summary"]["decision"]


ALL = ["phase1", "phase2", "phase3", "phase4"]


def test_suspect_phase1_reject_continues_and_sets_aside(run, tmp_path):
    result, ran = run({**INVOICE, "_gate": SUSPECT}, {1: [_failing("1.3")]})
    assert result["decision"] == "SET_ASIDE"
    assert ran == ALL
    decision = _decision(tmp_path)
    assert decision["final_decision"] == "SET_ASIDE"
    assert decision["rejection_template"] is None
    assert decision["rejection_reason"] is None
    assert _audit(tmp_path) == "SET_ASIDE"
    assert (
        case_projection.classify_verdict(decision["final_decision"])
        == "undecided"
    )


@pytest.mark.parametrize("phase", [2, 3, 4])
def test_suspect_reject_in_any_phase_sets_aside(run, tmp_path, phase):
    result, ran = run(
        {**INVOICE, "_gate": SUSPECT}, {phase: [_failing(f"{phase}.1")]}
    )
    assert result["decision"] == "SET_ASIDE"
    assert ran == ALL
    assert _decision(tmp_path)["rejection_template"] is None


def test_certain_failure_rejects_as_today(run, tmp_path):
    result, ran = run({**INVOICE, "_gate": CERTAIN}, {3: [_failing("3.1")]})
    assert result == {"decision": "REJECT", "phase": 3}
    assert ran == ["phase1", "phase2", "phase3"]
    assert _decision(tmp_path)["rejection_template"] == "template 3.1"


def test_gate_passed_rejects_as_today(run, tmp_path):
    result, ran = run({**INVOICE, "_gate": PASSED}, {2: [_failing("2.1")]})
    assert result == {"decision": "REJECT", "phase": 2}
    assert ran == ["phase1", "phase2"]


@pytest.mark.parametrize(
    "entry",
    [
        _failing("1.2"),
        _failing("2.2", "other_customer"),
        _failing("3.2", "unknown_vendor"),
    ],
)
def test_unchecked_step_reject_sets_aside(run, tmp_path, entry):
    phase = int(entry["step"][0])
    result, ran = run({**INVOICE, "_gate": PASSED}, {phase: [entry]})
    assert result["decision"] == "SET_ASIDE"
    assert ran == ALL
    assert _decision(tmp_path)["rejection_template"] is None


def test_checkable_failure_beside_unchecked_one_still_rejects(run, tmp_path):
    """A gate pass makes the checkable failure trustworthy."""
    result, _ = run(
        {**INVOICE, "_gate": PASSED},
        {2: [_failing("2.2", "other_customer"), _failing("2.1")]},
    )
    assert result == {"decision": "REJECT", "phase": 2}


@pytest.mark.parametrize(
    "extra",
    [{"document_type": "receipt"}, {"invoice_count": 2}],
)
def test_classification_reject_still_rejects(run, tmp_path, extra):
    result, ran = run(
        {**INVOICE, "_gate": SUSPECT}, extraction_extra=extra, real_phase1=True
    )
    assert result == {"decision": "REJECT", "phase": 1}
    assert ran == ["phase1"]
    assert _decision(tmp_path)["rejection_template"] in {
        "Document is not a valid Tax Invoice",
        "Multiple invoices in submission",
    }


def test_gemini_path_unchanged(run, tmp_path):
    result, ran = run(dict(INVOICE), {1: [_failing("1.2")]})
    assert result == {"decision": "REJECT", "phase": 1}
    assert ran == ["phase1"]
    assert _decision(tmp_path)["rejection_template"] == "template 1.2"


def test_gemini_path_records_no_gate_step(run, tmp_path):
    run(dict(INVOICE), real_phase1=True)
    phase1 = json.loads((tmp_path / "03_phase1_validation.json").read_text())
    assert "1.0" not in {v["step"] for v in phase1["validations"]}


def test_blank_scan_sets_aside_with_all_findings(run, tmp_path):
    """Both Inkling replies unusable: the placeholder invoice (AUD, UNKNOWN,
    zeros) must not reach a vendor as a rejection letter."""
    empty = gia.ExtractorAgent._empty_invoice(None)
    gate = {
        **SUSPECT,
        "failures": [
            {
                "code": "unreadable_reply",
                "message": "no JSON",
                "certain": False,
            },
            {
                "code": "unreadable_reply",
                "message": "no JSON again",
                "certain": False,
            },
        ],
    }
    result, ran = run(
        {**empty, "_gate": gate},
        {2: [_failing("2.1")], 3: [_failing("3.1")], 4: [_failing("4.1")]},
        real_phase1=True,
    )
    assert result["decision"] == "SET_ASIDE"
    assert ran == ALL
    phase1 = json.loads((tmp_path / "03_phase1_validation.json").read_text())
    assert phase1["decision"] == "REJECT"  # it would have, on made-up values
    for n in (2, 3, 4):
        assert (tmp_path / f"phase{n}.json").exists()
    decision = _decision(tmp_path)
    assert decision["final_decision"] == "SET_ASIDE"
    assert decision["rejection_template"] is None
    assert decision["rejection_reason"] is None
    post = json.loads((tmp_path / "Postprocessing_Data.json").read_text())
    assert "rejected" not in post["Outcome Message"]["Outcome Message"].lower()


def test_gate_finding_visible(run, tmp_path):
    run({**INVOICE, "_gate": SUSPECT}, real_phase1=True)
    phase1 = json.loads((tmp_path / "03_phase1_validation.json").read_text())
    found = [
        f
        for f in case_projection.findings({"phase1": phase1})
        if f["step"] == "1.0"
    ]
    assert len(found) == 1
    assert found[0]["rule"] == "Extraction gate"
    assert found[0]["passed"] is False
    assert found[0]["informational"] is True
    assert "total 1180 is not printed" in found[0]["evidence"]


PIPELINE_ERROR = {
    **SUSPECT,
    "failures": [
        {"code": "pipeline_error", "message": "our bug", "certain": False}
    ],
}


def test_crash_after_inkling_reply_sets_aside(run, tmp_path):
    """A failed 1.1 from extraction_failed is not classification: on an
    Inkling read it rests on our own crash, so it goes to a person."""
    result, ran = run(
        {**INVOICE, "_gate": PIPELINE_ERROR},
        extraction_extra={"extraction_failed": True},
        real_phase1=True,
    )
    phase1 = json.loads((tmp_path / "03_phase1_validation.json").read_text())
    failed = [
        v["step"]
        for v in phase1["validations"]
        if v["passed"] is False and not v.get("informational")
    ]
    assert failed == ["1.1"]  # only the extraction step fails
    assert result["decision"] == "SET_ASIDE"
    assert ran == ALL
    assert _decision(tmp_path)["rejection_template"] is None


def test_gemini_extraction_failure_rejects_as_today(run, tmp_path):
    result, ran = run(
        dict(INVOICE),
        extraction_extra={"extraction_failed": True},
        real_phase1=True,
    )
    assert result == {"decision": "REJECT", "phase": 1}
    assert ran == ["phase1"]
    assert (
        _decision(tmp_path)["rejection_template"]
        == "Document is not a valid Tax Invoice"
    )


def test_partial_gstin_read_never_rejects(run, tmp_path):
    """C1 end to end: the gate's gstin_partial is a doubt, so the 3.2 reject
    a truncated GSTIN would cause is set aside."""
    gate = {
        **SUSPECT,
        "read_by": "pdfplumber",
        "failures": [
            {
                "code": "gstin_partial",
                "message": "vendor_tax_id: copy the whole GSTIN",
                "certain": False,
            }
        ],
    }
    result, _ = run(
        {**INVOICE, "_gate": gate}, {3: [_failing("3.2", "matched")]}
    )
    assert result["decision"] == "SET_ASIDE"
    assert _decision(tmp_path)["rejection_template"] is None
