# Inkling extraction (Pro off) — design

Date: 2026-12-08. Status: draft for the user's approval.

## Intent

Gemini Pro reading each invoice (pipeline step 2) is most of the ~$0.06 per
invoice. The user wants Inkling (`thinkingmachines/Inkling-2-Mini`, via the
Hugging Face router) to read **every** invoice instead, with **Pro switched
off**, at about $0.003 per invoice — and Inkling's accuracy pushed as far as it
will go first.

Measured so far (`benchmark/experiments/hf_model.py`, a subset of fields):
on 100 benchmark invoices 44 pass every code check with 0 wrong values; on the
45 clean invoices 41 pass, all correct; 50/50 non-invoices are stopped.

## Decisions the user made

- **Option B:** Inkling only. No Pro fallback.
- **Invoices that fail the checks go to a person, never to an automatic
  rejection.** With Pro off nothing re-reads them, and a failed check cannot
  tell a bad invoice from a misread one (a misread GSTIN would otherwise make
  step 3.2 reject a valid invoice and send the supplier a rejection letter).
- **Approach 1:** a gate failure still runs phases 1–4 so the reviewer sees
  every finding (duplicate, bank change, PO mismatch) plus the failed checks;
  any REJECT becomes "needs review"; no rejection letter is produced.
- **Accuracy first, then the app.**
- Invoices going to Hugging Face and its inference provider is accepted **for
  now** (a new sub-processor; today invoices only go to Google Cloud).
- Decision 1 is **not** used as a gate (rejected 2026-12-08: it flagged 25 of
  40 good OCR reads). Gate decisions stay in code.

## Goals

1. Inkling extracts the **full** `InvoiceExtraction` schema the pipeline uses
   (`general_invoice_agent.py`), not just the benchmarked subset — per-line
   quantity, unit, unit price, HSN/SAC, tax rate, discount; other charges;
   place of supply; vendor name and address; bank details as printed; payment
   terms; service period; tax breakdown; document type.
2. Measured accuracy at least as good as today's experiment on the fields
   already scored, and scored on the newly added ones the answer key covers
   (`benchmark/harness/score.py` already scores line description, quantity,
   unit price, amount and HSN/SAC).
3. In the app, behind a setting, with Pro reachable again by flipping it.
4. Zero wrong values in invoices that pass the gate, on the benchmark.

## Non-goals

- Changing classification (Flash / Decision 1), line tagging (Flash), or OCR.
- Work-authorization form extraction (`_extract_waf`) stays on Gemini Pro:
  those forms are rare and outside this measurement. *(My call; see below.)*
- Hosting Inkling ourselves, or per-tenant opt-in for the data path.

## Anti-goals (a failure even if it "works")

- Any invoice auto-rejected, or a rejection letter generated, because of a
  value Inkling may have misread.
- A wrong value in an invoice marked touchless (AUTO + accept).
- The retry prompt teaching Inkling to "fix" the invoice (seen 2026-11:
  it repaired planted faults when asked to make numbers add up). Retry wording
  stays neutral.
- An Inkling outage treated as a bad document: it must retry like a Vertex
  outage (`LlmUnavailable`), not land in review.

## Part 1 — Accuracy (benchmark only, no app code)

Extend `benchmark/experiments/hf_model.py`. Each lever is measured on the same
fixed sample (100 invoices, seed 21, plus the 45 clean ones) and kept only if
it raises "pass with 0 wrong" or field accuracy:

1. **Full schema** in the prompt and JSON shape, mapped 1:1 to
   `InvoiceExtraction`. Gate checks extended where a new field can be checked
   in code (line quantity × unit price ≈ line amount; per-line tax rate is a
   valid GST slab; HSN/SAC printed in the text).
2. **Inkling-2-Small** (same router; about 2× the price, ~$0.006/invoice)
   against Mini.
3. **Gate covers every field a rejecting step reads** (user, 2026-12-08). First
   an audit: for each step that can REJECT (1.x–4.x), list the extraction
   fields it reads. Then each such field gets a code check — printed in the
   text, or consistent with other fields (e.g. per-line tax rate is a valid
   GST slab and line tax = amount × rate; place of supply matches the GSTIN
   state codes and the CGST/SGST vs IGST split). A field that cannot be
   checked in code makes that step's REJECT become review when Inkling
   extracted it.
4. **Prompt fixes** aimed at the most-missed fields after steps 1–3.

**No GSTIN look-alike repair on scans** (user, 2026-12-08): the existing
policy in `extraction_cleanup.py` stays — on scans a 1/I or 0/O look-alike is
never folded, so a forged tax ID cannot be turned into a valid one. Such scans
go to review. Text-layer PDFs keep today's repair.

**When Part 1 is done** (user, 2026-12-08): hard rule — 0 wrong values among
gate-passed invoices on every field the answer key scores; if any slip
through, tighten the gate until 0, whatever that costs in pass rate. Part 1
ends once levers 1–4 have been tried. There is no pass-rate target.

Output: a results table per lever, the field-by-step audit, and the chosen
configuration (model, prompt, render scale) written down before Part 2 starts.

## Part 2 — In the app

- **Setting:** `EXTRACTION_MODEL` = `inkling` | `gemini` (default `gemini`
  until the user switches it). `HF_TOKEN` is a Railway secret the user adds.
- **One shared gate module** in `invoice_processing/` holding the checks
  (printed-in-text, arithmetic, stops) and the Inkling client; the benchmark
  script imports it, so benchmark and production run the same code.
- **Where:** `ExtractorAgent._extract_invoice`. Input = the invoice text step 1
  already read (the classifier keeps it in `invoice_sources[].content`, with
  how it was read: text layer, Vision OCR, or Gemini Flash transcription as
  the last fallback) plus page images. Output goes through the existing
  `clean_extraction` and confidence evidence unchanged.
- **Gate result** stored on the extraction (e.g. `_gate: {passed, failures}`),
  each failure tagged **certain** or **suspect**.
- **Two outcomes** (user, 2026-12-08):
  - **Certain** — the code can tell the invoice itself is bad: a GSTIN read
    from the PDF's own text layer that fails its checksum; a document type or
    invoice count from step 1's classification (Flash / Decision 1, not
    Inkling). These behave exactly as today, including automatic rejection.
  - **Suspect** — could be a misread: anything read through OCR, a value not
    found in the text, arithmetic that does not add up, no line items found,
    Inkling's own document-type answer disagreeing with step 1. Then
    `_routing = "REVIEW"` and **no automatic rejection**: a phase that would
    REJECT records its finding and the pipeline continues to the next phase;
    the final verdict maps to "undecided" (`case_projection.machine_verdict`);
    no rejection template/letter is written; the case goes to the approval
    chain like any REVIEW invoice.
- **Gate passed** ⇒ the pipeline behaves as today, including automatic
  rejections — safe because the gate has checked every field a rejecting step
  reads (Part 1, lever 3).
- An unparseable or wrongly shaped Inkling reply after the retry is a
  **suspect** gate failure (review), not an empty-invoice rejection.
- **Reviewer sees** the failed gate checks next to the other findings.
- **Cost/audit:** the audit log and usage metrics record Inkling as the
  extraction model and its HF-reported cost.
- **Outage:** HTTP errors/timeouts and 401/402/429 from the router raise
  `LlmUnavailable` (retry, then dead-letter), never a document failure.
- Gemini is not fully gone with Pro off: Flash still classifies and tags
  lines, and transcribes a scan when Vision OCR fails.

## Verification

- Unit tests for the gate module (each check, the look-alike repair, neutral
  retry) and for "gate failed never rejects / never writes a letter".
- End-to-end benchmark (`benchmark/harness`) with `EXTRACTION_MODEL=inkling`
  vs the 2026-11-05 Pro run: decisions, touchless rate, wrong values in
  touchless invoices (must be 0), cost per invoice.
- CI as usual.

## Approaches considered

1. **Run the full pipeline; turn rejects into review (chosen).** Reviewer keeps
   every finding; one careful change where phases reject.
2. Stop early on a gate failure and go straight to review. Simpler, but the
   reviewer loses the duplicate/fraud/PO findings they need.
(Option A — Inkling first, Pro fallback — was offered and set aside by the
user for now.)

## Left to the builder

- Module and function names; exact JSON prompt wording (subject to "neutral
  retry" and "never correct the invoice").
- How the failed checks are shown in the workbench, as long as the reviewer
  can see them.
- The exact decision string for "undecided" (any value `classify_verdict`
  maps to undecided), and how later phases read state after an earlier
  phase's REJECT became a finding.

## My calls (flag if wrong)

- WAF extraction stays on Pro.
- Default setting stays `gemini` until the user flips it after Part 2's
  benchmark.
- One retry at most, neutral wording, as in the experiment.
