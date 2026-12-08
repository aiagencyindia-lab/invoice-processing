# Inkling Extraction (Pro off) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Inkling-2 reads every invoice in pipeline step 2 instead of Gemini Pro, behind a setting, with a code gate that sends possible misreads to review and never auto-rejects on them.

**Architecture:** Two new app modules — `inkling.py` (the Hugging Face client and full-schema prompt) and `extraction_gate.py` (the code checks, each failure tagged certain or suspect) — shared by the benchmark script and the pipeline. Part 1 (Tasks 1–6) builds them and tunes accuracy on the benchmark; Part 2 (Tasks 7–9) wires them into `ExtractorAgent` and the phase-rejection path.

**Tech Stack:** Python 3.12, httpx, pypdfium2 (via pdfplumber), pydantic, pytest; HF router `https://router.huggingface.co/v1/chat/completions`.

**Spec:** `docs/superpowers/specs/2026-12-08-inkling-extraction-design.md`

## Global Constraints

- Setting `EXTRACTION_MODEL` = `inkling` | `gemini`; default `gemini`.
- Secret `HF_TOKEN` from the environment; never logged, never in artifacts.
- Model ids: `thinkingmachines/Inkling-2-Mini` (default), `thinkingmachines/Inkling-2-Small` (candidate).
- At most one retry; retry wording neutral ("you may have copied something wrongly… do not correct the invoice"). Prompt always says never correct the invoice.
- Gate failed (suspect) ⇒ never an automatic REJECT, never a rejection template/letter; final decision `SET_ASIDE` (maps to "undecided" in `case_projection.classify_verdict`).
- Certain failures: GSTIN from the text layer (`extraction_method == "pdfplumber"`) failing its checksum; document type / invoice count from step 1 classification. These behave as today.
- No GSTIN look-alike folding on scans (`extraction_cleanup.read_as_printed` policy unchanged).
- Part 1 bar: 0 wrong values among gate-passed invoices on every field `benchmark/harness/score.py` scores; tighten the gate until true. No pass-rate target.
- Work-authorization extraction (`_extract_waf`) stays on Gemini Pro.
- Router HTTP errors, timeouts, 401/402/429/5xx ⇒ `llm_guard.LlmUnavailable`.
- Stage explicit paths only; never stage `.impeccable/hook.cache.json` or `3.sh`.

## Review Focus

- A 200 reply that is not one JSON object (a list, prose, truncated JSON) ⇒ suspect gate failure "unreadable reply", case goes to review; never an empty-invoice 1.1 rejection. (Task 2 + Task 8 tests.)
- Router out of credit (402), rate-limited (429), or hanging past the deadline ⇒ `LlmUnavailable`, job retried, no case artifacts written. (Task 2 tests.)
- Request too large (413) for a long PDF ⇒ suspect gate failure, not an outage loop. (Task 2 test.)
- Scan whose text came from the Gemini transcription fallback (`extraction_method == "gemini"`) ⇒ treated like OCR: its failures are suspect, never certain. (Task 1 test.)
- Blank or unreadable scan (no text) ⇒ every printed-value check fails ⇒ suspect ⇒ `SET_ASIDE`, all four phases' findings present. (Task 8 test.)

---

### Task 1: Shared gate module

**Files:**
- Create: `invoice_processing/extraction_gate.py`
- Test: `tests/test_extraction_gate.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class GateFailure: code: str; message: str; certain: bool`
  - `def flat(text: str) -> str` (from `hf_model._flat`, spaces kept)
  - `def printed(value, flat_text: str, amount: bool) -> bool` (from `hf_model.printed`)
  - `def check(got: dict, text: str, read_by: str) -> list[GateFailure]` — `got` uses `InvoiceExtraction` keys (`line_items`, `amount_ex_tax`, …); `read_by` is `"pdfplumber" | "vision" | "gemini"`. Covers today's experiment checks (`hf_model.stops` + `hf_model.problems`), renamed to app keys.
  - `def retry_note(failures: list[GateFailure]) -> str` — the neutral retry text; empty when nothing is retryable (stops are not retried).

- [ ] **Step 1: Write the failing tests**

```python
def test_text_layer_bad_gstin_is_certain():
    got = valid_invoice(vendor_tax_id="27AAAAA0000A1Z0")  # fails checksum, printed
    fs = check(got, text_with(got), read_by="pdfplumber")
    assert any(f.code == "gstin_checksum" and f.certain for f in fs)

def test_ocr_bad_gstin_is_suspect():
    for read_by in ("vision", "gemini"):
        fs = check(bad_gstin_invoice, text_with(bad_gstin_invoice), read_by=read_by)
        assert all(not f.certain for f in fs)

def test_value_not_printed_is_suspect():
    fs = check(valid_invoice(invoice_total_inc_tax=999.0), TEXT_WITHOUT_999, "pdfplumber")
    assert [f.code for f in fs] == ["not_printed"] and not fs[0].certain

def test_amount_with_spaces_not_glued():  # "4,897.80 18%" must not read as 4897.8018
    assert printed(4897.80, flat("Total 4,897.80 18%"), amount=True)

def test_clean_invoice_has_no_failures():
    assert check(valid_invoice(), text_with(valid_invoice()), "pdfplumber") == []

def test_retry_note_is_neutral():
    note = retry_note([GateFailure("tax_parts", "…", False)])
    assert "do not correct the invoice" in note and "add up" not in note.lower()
```

`valid_invoice` / `text_with` are small fixtures in the test file building a two-line intra-state invoice whose numbers add up.

- [ ] **Step 2: Run** `uv run pytest tests/test_extraction_gate.py -v` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** by moving the logic from `benchmark/experiments/hf_model.py` (`_flat`, `printed`, `stops`, `problems`), mapped to app keys. `certain=True` only for `gstin_checksum` with `read_by == "pdfplumber"`.
- [ ] **Step 4: Run** the tests — Expected: PASS. Also `uv run ruff check invoice_processing/extraction_gate.py && uv run ruff format --check invoice_processing/extraction_gate.py`.
- [ ] **Step 5: Commit** `git add invoice_processing/extraction_gate.py tests/test_extraction_gate.py && git commit -m "Extraction gate: shared code checks, certain vs suspect."`

### Task 2: Inkling client with the full-schema prompt

**Files:**
- Create: `invoice_processing/inkling.py`
- Test: `tests/test_inkling.py`

**Interfaces:**
- Consumes: `extraction_gate.retry_note`.
- Produces:
  - `MODEL: str` (env `INKLING_MODEL`, default `thinkingmachines/Inkling-2-Mini`), `SCALE: float = 3.0`, `DEADLINE_S = 240`.
  - `class InklingReplyError(ValueError)` — reply unusable (not one JSON object, wrong shape, 413).
  - `def page_images(pdf: Path, scale: float = SCALE) -> list[str]` — base64 JPEGs, rendered under a module lock (pdfium is not thread-safe).
  - `def extract(pdf: Path, text: str, note: str = "") -> tuple[dict, dict]` — returns `(invoice dict with InvoiceExtraction keys, {"model", "cost_usd", "tokens"})`.
- Prompt: covers every `InvoiceExtraction` field (incl. per-line `quantity, unit, unit_price, amount_ex_tax, hsn_sac, tax_rate, line_discount, line_discount_pct`; `other_charges`; `place_of_supply`; `vendor_name`, `vendor_address`; bank fields; `payment_terms`; service period; `tax_breakdown`; `document_type`; `cgst/sgst/igst_amount`; `round_off`; `subtotal`, `discount`) plus `invoice_count`. Keeps the experiment's rules: copy from the text, charges/discount/round-off/tax rows are not lines, no table ⇒ `[]`, never correct the invoice.

- [ ] **Step 1: Write the failing tests** (httpx `MockTransport` via a module-level client factory)

```python
def test_router_errors_are_outages():
    for status in (401, 402, 429, 500, 503):
        with mocked_router(status=status), pytest.raises(LlmUnavailable):
            extract(PDF, "text")

def test_timeout_is_outage():
    with mocked_router(raise_exc=httpx.ReadTimeout("x")), pytest.raises(LlmUnavailable):
        extract(PDF, "text")

def test_413_is_unusable_reply_not_outage():
    with mocked_router(status=413), pytest.raises(InklingReplyError):
        extract(PDF, "text")

def test_list_or_prose_reply_is_unusable():
    for body in ('[{"a": 1}]', "Sorry, I cannot", '{"invoice_number": "A1", '):
        with mocked_router(content=body), pytest.raises(InklingReplyError):
            extract(PDF, "text")

def test_fenced_json_and_trailing_text_parse():
    with mocked_router(content='```json\n{"invoice_number": "A1", "line_items": []}\n``` thanks'):
        inv, usage = extract(PDF, "text")
    assert inv["invoice_number"] == "A1" and usage["model"] == MODEL

def test_token_never_in_error_text(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_secret123")
    with mocked_router(status=500), pytest.raises(LlmUnavailable) as e:
        extract(PDF, "text")
    assert "hf_secret123" not in str(e.value)
```

- [ ] **Step 2: Run** `uv run pytest tests/test_inkling.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** from `hf_model.ask` / `_post_with_deadline` / `page_images`; reply parsing with `json.JSONDecoder().raw_decode` from the first `{`, then the shape check (dict, `line_items` a list of dicts). Overall deadline via a future with `result(timeout=DEADLINE_S)`.
- [ ] **Step 4: Run** the tests — Expected: PASS; ruff check + format clean.
- [ ] **Step 5: Commit** `git add invoice_processing/inkling.py tests/test_inkling.py && git commit -m "Inkling client: full-schema extraction over the HF router."`

### Task 3: Field-by-step audit

**Files:**
- Create: `docs/superpowers/specs/2026-12-08-inkling-field-audit.md`

- [ ] **Step 1:** For every validation in `Phase1ValidatorAgent`–`Phase4ValidatorAgent` (`general_invoice_agent.py`) that can set `passed: False` without `informational`, list: step id, the extraction fields it reads, and one of: **covered** (an existing gate check), **add check** (name the code check — printed in text, or a consistency rule), **cannot check** (no code check possible).
- [ ] **Step 2:** Fixed rules to use where they apply: per-line `tax_rate` ∈ {0, 0.0025, 0.03, 0.05, 0.12, 0.18, 0.28, 0.40}; line `quantity × unit_price − line_discount` within ₹1 of `amount_ex_tax`; `hsn_sac` printed; `place_of_supply` state code consistent with the GSTIN state codes and the CGST/SGST-vs-IGST split; `po_number` and `work_authorization_reference` printed.
- [ ] **Step 3: Commit** `git add docs/superpowers/specs/2026-12-08-inkling-field-audit.md && git commit -m "Audit: fields each rejecting step reads, and the gate check for each."`

### Task 4: Gate checks from the audit

**Files:**
- Modify: `invoice_processing/extraction_gate.py`
- Test: `tests/test_extraction_gate.py`

**Interfaces:**
- Produces: `UNCHECKABLE_STEPS: frozenset[str]` — step ids the audit marked **cannot check**; one new failure `code` per **add check** row (all `certain=False`).

- [ ] **Step 1: Write the failing tests** — one per **add check** row, each a valid invoice with exactly that field broken, asserting the row's `code` appears; plus `test_unchecked_steps_match_audit` asserting `UNCHECKABLE_STEPS` equals the audit's **cannot check** set.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** the checks inside `check()`.
- [ ] **Step 4: Run** `uv run pytest tests/test_extraction_gate.py -v` — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Extraction gate: a check for every field a rejecting step reads."` (explicit paths).

### Task 5: Benchmark on the shared modules, full-schema scoring

**Files:**
- Modify: `benchmark/experiments/hf_model.py`

**Interfaces:**
- Consumes: `inkling.extract`, `inkling.page_images`, `extraction_gate.check`, `extraction_gate.retry_note`, `benchmark.harness.score._match`.

- [ ] **Step 1:** Replace the script's own prompt/client/checks with the shared modules (keep `invoice_text`, `run_one`, `report`, `main`, resume, `os._exit`). `run_one` passes `read_by` = `"pdfplumber"` or `"vision"`.
- [ ] **Step 2:** Score lines on the same keys `score.extraction_metrics` uses (`description, quantity, unit_price, amount_ex_tax, hsn_sac`). "Unsafe" = gate passed and any scored header/total/line field wrong.
- [ ] **Step 3: Run** baseline, Mini, full schema:
  `uv run python -m benchmark.experiments.hf_model --n 100 --seed 21 --out benchmark/runs/inkling-full-mini --scale 3 --workers 4` and the 45 clean invoices (`--ids` from ground truth with no `faults`) to `benchmark/runs/inkling-full-mini-clean`. Rerun the same command once to retry network errors.
  Expected: report written; note pass count and unsafe count.
- [ ] **Step 4: Commit** `git add benchmark/experiments/hf_model.py && git commit -m "Benchmark: Inkling experiment on the shared gate and client."`

### Task 6: Accuracy levers and the chosen configuration

**Files:**
- Modify: `invoice_processing/inkling.py` (prompt wording, `MODEL`/`SCALE` defaults only)
- Modify: `invoice_processing/extraction_gate.py` (only to tighten)
- Create: `docs/superpowers/specs/2026-12-08-inkling-results.md`

- [ ] **Step 1:** Run Inkling-2-Small (`INKLING_MODEL=thinkingmachines/Inkling-2-Small`) on the same two id sets to `benchmark/runs/inkling-full-small{,-clean}`.
- [ ] **Step 2:** From the better model's reports, take the three most-missed fields; one prompt change per field; rerun; keep a change only if pass count rises or field accuracy rises with unsafe still 0.
- [ ] **Step 3:** If unsafe > 0 on any run kept, add or tighten a gate check (with a test in `tests/test_extraction_gate.py`) until unsafe = 0 on both sets.
- [ ] **Step 4:** Write the results doc: one table per lever (pass / unsafe / field accuracy / cost per invoice), the chosen `MODEL`, `SCALE`, prompt, and the final unsafe = 0 evidence. Set the defaults in `inkling.py` to the choice.
- [ ] **Step 5: Run** `uv run pytest tests/test_extraction_gate.py tests/test_inkling.py -q` — Expected: PASS.
- [ ] **Step 6: Commit** (explicit paths) `git commit -m "Inkling: chosen model and prompt, unsafe 0 on the benchmark."`

### Task 7: Extractor uses Inkling when the setting says so

**Files:**
- Modify: `invoice_processing/shared_libraries/acting/general_invoice_agent.py` (`_GCPConfig`, `ExtractorAgent.run`, `_extract_invoice`)
- Test: `tests/test_inkling_extractor.py`

**Interfaces:**
- Consumes: `inkling.extract`, `inkling.InklingReplyError`, `extraction_gate.check`, `extraction_gate.retry_note`.
- Produces: on the extraction invoice dict, `_gate = {"model": str, "passed": bool, "failures": [{"code", "message", "certain"}], "retried": bool, "read_by": str, "cost_usd": float}`; `_routing = "REVIEW"` whenever `_gate["passed"]` is false.

- [ ] **Step 1: Write the failing tests** (monkeypatch `inkling.extract`)

```python
def test_gemini_setting_never_calls_inkling(monkeypatch): ...   # EXTRACTION_MODEL unset
def test_passing_reply_skips_pro_and_records_gate(monkeypatch):
    # call_gemini_with_pdf patched to raise; extraction succeeds from Inkling
    assert inv["_gate"]["passed"] and inv["_gate"]["model"] == inkling.MODEL
def test_failed_check_retries_once_then_reviews(monkeypatch):
    assert calls == 2 and not inv["_gate"]["passed"] and inv["_routing"] == "REVIEW"
def test_unusable_reply_is_suspect_not_extraction_failure(monkeypatch):
    # inkling.extract raises InklingReplyError
    assert out["extraction_failed"] is False
    assert inv["_gate"]["failures"][0]["code"] == "unreadable_reply"
def test_outage_propagates(monkeypatch):   # LlmUnavailable raised out of ExtractorAgent.run
def test_text_comes_from_classification(monkeypatch):
    # invoice_sources[0] has content="X" and extraction_method="vision"; inkling.extract receives "X"; _gate["read_by"] == "vision"
```

- [ ] **Step 2: Run** `uv run pytest tests/test_inkling_extractor.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement.** `EXTRACTION_MODEL` read like the other `_GCPConfig` env values. In `run`, pass the source dict to `_extract_invoice`; the Inkling path: `extract` → `check` → at most one retry with `retry_note` (no retry when only stops) → `check` again → `_gate`. Record usage in the metrics store under the Inkling model with its `cost_usd`. `clean_extraction` and confidence evidence run as today; then force `_routing = "REVIEW"` if the gate failed.
- [ ] **Step 4: Run** the new tests and `uv run pytest tests/test_extraction_cleanup.py tests/test_checksum_after_cleanup.py tests/test_pipeline_progress.py -q` — Expected: PASS.
- [ ] **Step 5: Commit** (explicit paths) `git commit -m "Extractor: Inkling path behind EXTRACTION_MODEL, gate on the result."`

### Task 8: A suspect gate never rejects

**Files:**
- Modify: `invoice_processing/shared_libraries/acting/general_invoice_agent.py` (`_run_pipeline`, `Phase1ValidatorAgent`)
- Test: `tests/test_inkling_no_reject.py`

**Interfaces:**
- Consumes: `_gate` from Task 7; `extraction_gate.UNCHECKABLE_STEPS`.
- Produces: `def _suspect(extraction: dict) -> bool` — true when `_gate` exists and has any non-certain failure; a phase-1 validation `{"step": "1.0", "rule": "Extraction gate", "passed": <gate passed>, "informational": True, "evidence": <failure messages>}` whenever `_gate` exists.

- [ ] **Step 1: Write the failing tests** (stub agents as in `tests/test_pipeline_progress.py`)

```python
def test_suspect_phase1_reject_continues_and_sets_aside(tmp_path, monkeypatch):
    result = run_with(gate=suspect, phase1="REJECT")
    assert result["decision"] == "SET_ASIDE"
    assert ran == ["phase1", "phase2", "phase3", "phase4"]
    assert read_decision(tmp_path)["rejection_template"] is None
def test_certain_failure_rejects_as_today(...):      # gate certain only, phase3 REJECT -> "REJECT", phase 4 not run
def test_gate_passed_rejects_as_today(...):          # no suspect failures -> REJECT unchanged
def test_unchecked_step_reject_sets_aside(...):      # gate passed, phase rejects on a step in UNCHECKABLE_STEPS -> SET_ASIDE
def test_classification_reject_still_rejects(...):   # suspect gate, but phase 1 rejects on step 1's document type / invoice count -> "REJECT"
def test_gemini_path_unchanged(...):                  # no _gate -> REJECT exactly as today
def test_blank_scan_sets_aside_with_all_findings(...):  # empty text, gate all not_printed -> SET_ASIDE, phases 1-4 validations present
def test_gate_finding_visible(...):                   # case_projection.findings() contains step "1.0" with the failure messages
```

- [ ] **Step 2: Run** `uv run pytest tests/test_inkling_no_reject.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** in `_run_pipeline`: a REJECT whose failed validations all come from step 1's classification (the 1.1 "not a valid Tax Invoice" outcome and 1.5 single-invoice, read from `extraction["invoice_count"]` / classification, not from Inkling) still rejects as today. Otherwise, after each phase, if it returned REJECT and (`_suspect(extraction)` or the failed step ∈ `UNCHECKABLE_STEPS` under the Inkling path) — keep its validations, continue to the next phase with the result treated as CONTINUE; at the end call `OutputGeneratorAgent.run(..., "SET_ASIDE", None, None)` and audit with `"SET_ASIDE"`. Otherwise `_handle_phase_rejection` as today.
- [ ] **Step 4: Run** the new tests plus `uv run pytest tests/ -q -x` — Expected: all PASS.
- [ ] **Step 5: Commit** (explicit paths) `git commit -m "Pipeline: a suspect Inkling read goes to review, never an automatic rejection."`

### Task 9: End-to-end benchmark, docs, PR

**Files:**
- Modify: `README.md` (models line, setting), `docs/PENDING.md` (status; HF_TOKEN on Railway; HF as sub-processor), `.env.example` if present (`EXTRACTION_MODEL`, `HF_TOKEN`, `INKLING_MODEL`)

- [ ] **Step 1: Run** the full pipeline benchmark with Inkling:
  `EXTRACTION_MODEL=inkling uv run python -m benchmark.harness.run --run inkling-e2e --profile benchmark/harness/profiles/baseline.json --subset-file <the 100 + 45 ids>`
  then `uv run python -m benchmark.harness.compare benchmark/runs/prod-2026-11-05 benchmark/runs/inkling-e2e` (check `compare.py --help` for exact args).
  Expected: 0 touchless invoices with a wrong scored field; 0 automatic REJECTs whose case had a suspect gate; cost per invoice reported.
- [ ] **Step 2:** Add the end-to-end table to `docs/superpowers/specs/2026-12-08-inkling-results.md`; update README and PENDING.
- [ ] **Step 3: Run** CI's checks locally: `uv run ruff check . && uv run ruff format --check . && uv run pytest tests/ -q` — Expected: clean, all pass.
- [ ] **Step 4: Commit and open the PR** (explicit paths; push as aiagencyindia-lab; merge only on the user's word).
