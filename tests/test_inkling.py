import contextlib
import json
import time
from pathlib import Path

import httpx
import pypdfium2
import pytest

from invoice_processing import inkling
from invoice_processing.extraction_gate import GateFailure, retry_note
from invoice_processing.inkling import MODEL, InklingReplyError, extract
from invoice_processing.llm_guard import LlmUnavailable

PDF = Path("x.pdf")


@pytest.fixture(autouse=True)
def _no_render_no_sleep(monkeypatch):
    monkeypatch.setattr(
        inkling, "page_images", lambda pdf: ["data:image/jpeg;base64,AA"]
    )
    monkeypatch.setattr(inkling, "_sleep", lambda s: None)
    monkeypatch.setenv("HF_TOKEN", "hf_test")


@contextlib.contextmanager
def mocked_router(
    status=200, content=None, raise_exc=None, usage=None, seen=None
):
    def handler(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        if raise_exc:
            raise raise_exc
        if status != 200:
            return httpx.Response(status, text="boom")
        reply = content if content is not None else '{"line_items": []}'
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": reply}}],
                "usage": usage or {},
            },
        )

    orig = inkling._client
    inkling._client = lambda: httpx.Client(
        transport=httpx.MockTransport(handler)
    )
    try:
        yield
    finally:
        inkling._client = orig


def test_router_errors_are_outages():
    # 403/404: a token without permission, a gated or misspelt model. Every
    # call fails the same way; that is misconfiguration, not the invoice.
    for status in (401, 402, 403, 404, 429, 500, 503):
        with mocked_router(status=status), pytest.raises(LlmUnavailable):
            extract(PDF, "text")


def test_timeout_and_connection_errors_are_outages():
    for exc in (httpx.ReadTimeout("x"), httpx.ConnectError("x")):
        with mocked_router(raise_exc=exc), pytest.raises(LlmUnavailable):
            extract(PDF, "text")


def test_deadline_exceeded_is_outage(monkeypatch):
    monkeypatch.setattr(inkling, "DEADLINE_S", 0)

    def slow():
        time.sleep(0.3)
        return httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200))
        )

    monkeypatch.setattr(inkling, "_client", slow)
    with pytest.raises(LlmUnavailable):
        extract(PDF, "text")


def test_slow_5xx_stops_at_the_call_budget(monkeypatch):
    """A router that answers 503 slowly must not hold the worker past the
    queue lease: the attempts stop once the budget would be spent, and no
    request may wait longer than what is left of it."""
    now = [0.0]
    timeouts = []

    def slow_post(body, token, timeout):
        timeouts.append(timeout)
        now[0] += min(inkling.DEADLINE_S - 10, timeout)  # slow, or cut off
        return httpx.Response(503)

    monkeypatch.setattr(inkling, "_clock", lambda: now[0])
    monkeypatch.setattr(
        inkling, "_sleep", lambda s: now.__setitem__(0, now[0] + s)
    )
    monkeypatch.setattr(inkling, "_post", slow_post)
    with pytest.raises(LlmUnavailable):
        extract(PDF, "text")
    assert now[0] <= inkling.BUDGET_S
    assert len(timeouts) < 4
    assert all(t <= inkling.DEADLINE_S for t in timeouts)
    assert inkling.BUDGET_S * 2 <= 600 / 2  # extract + retry: half the lease


def test_429_is_retried_before_giving_up():
    seen = []
    with mocked_router(status=429, seen=seen), pytest.raises(LlmUnavailable):
        extract(PDF, "text")
    assert len(seen) == 4


def test_413_and_other_4xx_are_unusable_reply_not_outage():
    for status in (413, 400, 422):
        with mocked_router(status=status), pytest.raises(InklingReplyError):
            extract(PDF, "text")


def test_list_or_prose_reply_is_unusable():
    for body in ('[{"a": 1}]', "Sorry, I cannot", '{"invoice_number": "A1", '):
        with mocked_router(content=body), pytest.raises(InklingReplyError):
            extract(PDF, "text")


def test_wrong_shape_and_schema_errors_are_unusable():
    for body in (
        '{"line_items": "none"}',
        '{"line_items": [1]}',
        '{"line_items": [], "tax_amount": "lots"}',
    ):
        with mocked_router(content=body), pytest.raises(InklingReplyError):
            extract(PDF, "text")


def test_fenced_json_and_trailing_text_parse():
    reply = '```json\n{"invoice_number": "A1", "line_items": []}\n``` thanks'
    with mocked_router(content=reply):
        inv, usage = extract(PDF, "text")
    assert inv["invoice_number"] == "A1" and usage["model"] == MODEL


def test_amounts_are_floats_with_sign_and_invoice_count_passes_through():
    reply = json.dumps(
        {
            "round_off": "-0.40",
            "invoice_count": 2,
            "document_type": "tax_invoice",
            "line_items": [{"description": "d", "amount_ex_tax": "10.50"}],
        }
    )
    with mocked_router(
        content=reply, usage={"cost": 0.002, "total_tokens": 900}
    ):
        inv, usage = extract(PDF, "text")
    assert inv["round_off"] == -0.4
    assert inv["line_items"][0]["amount_ex_tax"] == 10.5
    assert inv["invoice_count"] == 2 and inv["document_type"] == "tax_invoice"
    assert usage == {"model": MODEL, "cost_usd": 0.002, "tokens": 900}


def test_usage_defaults_when_router_omits_it():
    with mocked_router():
        _, usage = extract(PDF, "text")
    assert usage["cost_usd"] == 0.0 and usage["tokens"] == 0


def test_note_reaches_the_prompt_and_prompt_forbids_correcting():
    seen = []
    with mocked_router(seen=seen):
        extract(
            PDF,
            "the text",
            note=retry_note(
                [GateFailure("total_parts", "total 5 not printed", False)]
            ),
        )
    sent = seen[0]["messages"][0]["content"][0]["text"]
    head = "may have copied something wrongly"
    assert (
        "- total 5 not printed" in sent and "do not correct the invoice" in sent
    )
    assert sent.count(head) == 1
    # the base prompt itself says "do not add up"; only the note must not
    assert "add up" not in sent.replace(inkling.PROMPT, "")
    assert "Never correct the invoice" in sent and "the text" in sent


def test_token_never_in_error_text(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_secret123")
    for kw in (
        {"status": 500},
        {"raise_exc": httpx.ReadTimeout("hf_secret123")},
    ):
        with mocked_router(**kw), pytest.raises(LlmUnavailable) as e:
            extract(PDF, "text")
        assert "hf_secret123" not in str(e.value)


def test_missing_token_is_outage(monkeypatch):
    monkeypatch.delenv("HF_TOKEN")
    with pytest.raises(LlmUnavailable):
        extract(PDF, "text")


def test_page_images_renders_one_jpeg_per_page(tmp_path, monkeypatch):
    monkeypatch.undo()  # the autouse stub replaced page_images
    doc = pypdfium2.PdfDocument.new()
    doc.new_page(50, 50)
    doc.new_page(50, 50)
    p = tmp_path / "a.pdf"
    doc.save(str(p))
    out = inkling.page_images(p, scale=1)
    assert len(out) == 2 and out[0].startswith("data:image/jpeg;base64,")


def test_numbers_in_string_fields_are_coerced():
    reply = json.dumps(
        {
            "invoice_number": 123,
            "bank_account_number": 123456789012,
            "line_items": [
                {"description": "d", "hsn_sac": 8471},
                {"description": None, "amount_ex_tax": 1},
            ],
        }
    )
    with mocked_router(content=reply):
        inv, _ = extract(PDF, "text")
    assert inv["invoice_number"] == "123"
    assert inv["bank_account_number"] == "123456789012"
    assert inv["line_items"][0]["hsn_sac"] == "8471"
    assert inv["line_items"][1]["description"] == ""


def test_omitted_keys_come_back_none_not_schema_defaults():
    with mocked_router(content='{"invoice_number": "A1", "line_items": []}'):
        inv, _ = extract(PDF, "text")
    for k in (
        "currency",
        "invoice_total_inc_tax",
        "vendor_name",
        "invoice_date",
    ):
        assert inv[k] is None
    assert inv["invoice_number"] == "A1"
