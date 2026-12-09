# Inkling extraction: levers tried, and the chosen configuration

Task 6 of the Inkling extraction plan. Benchmark: `benchmark/experiments/hf_model.py`,
`--scale 3 --workers 4`. Two sets:

- **full**: `--n 100 --seed 21` (100 invoices, many with planted faults)
- **clean**: the 45 fault-free invoices (32 text layer, 13 scans)

**Unsafe** = gate passed with a scored field wrong. **Field accuracy** = 1 - wrong
scored fields / scored slots (header and total fields plus line count, and 5
fields per extracted line), over all invoices, gate-passed or not. Cost is the
mean Hugging Face cost per invoice from each report (retries included).

Every number below was measured with the gate at 64917c5 and the final scorer (commit 2c06214;
64917c5 was later reverted, see item 3): each run was re-gated and re-scored offline with `--rescore`, which
now re-runs `extraction_gate.check` on the stored final reading (the
gate-worded retry is not replayed offline).

## Gate and scorer changes made first

1. **`hsn_missing` (tightening).** When the text has an HSN/SAC label (the
   same `\b(HSN|SAC)\b` test R10 uses), a line with a null `hsn_sac` fails, as
   a suspect failure. It fired on none of the stored reads.
2. **TECH-INV-082 was not a misread.** It is a `NO_TAX_BREAKUP` invoice, and
   the generator drops the HSN/SAC column for that variant
   (`gen_render.render_invoice_pdf`: `show_hsn = show_gstin and show_tax`).
   `998314` is printed nowhere on it, so Inkling's null is right. So
   `hsn_missing` does not fire on it either: the invoice has no HSN label. The
   scorer now expects no HSN for the four variants that print no HSN column
   (`NO_HSN_COLUMN` in `hf_model.py`). An HSN invented on such an invoice is
   still scored wrong, because `_match` treats a value against an empty
   expected value as wrong.
3. **`currency_printed` on scans: tried, then reverted (86e8f5e).** Vision
   reads a printed ₹ as `*`, so a perfect extraction (`INR`) failed
   `currency_printed` on 7 of the 13 clean scans. A rule that read `*`+digit as
   ₹ on OCR text was added in 64917c5 and then reverted. Review found that any
   `*` before a digit (a footnote `*1`, a masked account `****1234`) let a wrong
   `INR` through on a scan printing AUD, AED, SGD or CHF, and AUD is the
   purchase-order default currency. The rule gained no passes, because every
   scan fails `line_row_mismatch`. The gate's currency check is back to how it
   was before Task 6.

## Lever 1: model (prompt unchanged)

| Model | full pass | full unsafe | full field acc | full $/inv | clean pass | clean unsafe | clean field acc | clean $/inv |
|---|---|---|---|---|---|---|---|---|
| Inkling-2-Mini (baseline `inkling-gate-v3*`) | 25/100 | 0 | 0.9671 | 0.00255 | 30/45 | 0 | 0.9971 | 0.00234 |
| Inkling-2-Small (`inkling-full-small*`) | 24/100 | 0 | 0.9702 | 0.00796 | 32/45 | 0 | 0.9971 | 0.00760 |

Small costs about 3.2 times as much for a mixed result (-1 full, +2 clean,
which is the clean ceiling of 32 text-layer invoices). The prompt levers ran
on Mini: on Small the budget allowed only two.

## Lever 2: prompt changes (Mini, cumulative)

The most-missed scored fields on the baseline were `vendor_tax_id` (16),
`tax_amount` (11) and `invoice_total_ex_tax` (10), then
`work_authorization_reference` (8). Most `tax_amount` and `invoice_total_ex_tax`
misses are `TOTAL_ONLY` invoices: the ground truth has a value the invoice
does not print, and the reading is null. They are not misreads, and the stop
`no_line_items` fails them anyway. So the levers went to the real misses, plus
one gate-failure cause.

| Change | full pass | full unsafe | full field acc | full $/inv | clean pass | clean unsafe | clean field acc | clean $/inv | Kept |
|---|---|---|---|---|---|---|---|---|---|
| P1 GSTIN on scans (`inkling-p1*`) | 24/100 | 0 | 0.9761 | 0.00243 | 28/45 | 0 | 0.9977 | 0.00246 | yes: accuracy up (`vendor_tax_id` wrong 16 to 9) |
| P1+P2 discount sign (`inkling-p2*`) | 26/100 | 0 | 0.9743 | 0.00257 | 31/45 | 0 | 0.9977 | 0.00242 | yes: pass up |
| P1+P2+P3 WA label (`inkling-p3*`) | 26/100 | 0 | 0.9760 | 0.00269 | 31/45 | 0 | 0.9970 | 0.00235 | yes: `work_authorization_reference` wrong 7 to 3 (full), 2 to 0 (clean); total wrong fields 88 to 82 |
| check: Small + P1+P2+P3 (`inkling-p3-small*`) | 25/100 | 0 | 0.9792 | 0.00924 | 31/45 | 0 | 0.9994 | 0.00829 | model not chosen |

- **P1** (`vendor_tax_id`, `customer_tax_id`): the prompt called the text
  exact, so Mini copied OCR look-alikes (`241TCCR…` for `24ITCCR…`). It now
  says OCR can confuse 1/I, 0/O, 5/S, 8/B, 2/Z, and that where the image and
  the text differ on a character of an identifier, the model copies the
  image. This asks for a faithful reading, not a correction. On a scan such a
  value is no longer in the OCR text, so the gate still fails it
  (`not_printed`), and it cannot make a scan pass. P1's pass dip came from
  something else: Mini read "Less: Discount - ₹1,18,619.28" as a negative
  discount on 4 clean invoices (6 in the baseline full run, on other
  invoices). That is what P2 fixes.
- **P2** (gate codes `lines_subtotal`, `subtotal_parts`, `tax_rate_basis`):
  `discount` is the positive sum taken off. "Less: Discount - 1,250.00" is
  1250.00, and only `round_off` keeps its printed sign. P2 removed every
  negative discount (0 in both sets).
- **P3** (`work_authorization_reference`): only a value labelled Work
  Authorization, Work Order, WA or WO counts. The buyer's own order or
  requisition reference ("Order Ref. (yours)", `MFG-REQ-296`) is not one, and
  with nothing so labelled the field is null.

The prompt still ends "Never correct the invoice…", and no wording asks for
numbers to add up.

## Chosen configuration

- `MODEL = thinkingmachines/Inkling-2-Mini`: the default, still overridable
  by `INKLING_MODEL`. It matches or beats Small on pass count (26 vs 25, 31 vs
  31) at about 30% of the cost. Small's higher field accuracy is on invoices
  the gate sends to review anyway.
- `SCALE = 3.0`: unchanged, and the only scale run.
- Prompt: `invoice_processing.inkling.PROMPT` as committed with P1, P2 and P3.
- Gate: `extraction_gate` at 86e8f5e (`hsn_missing` added; the scan
  rupee-sign rule reverted).

## Evidence: unsafe = 0

Final configuration (`benchmark/runs/inkling-p3`, `inkling-p3-clean`), re-gated
and re-scored with the gate at 64917c5 and the final scorer. The revert can only
fail more scans on `currency_printed`, and no scan passes the gate anyway
(`line_row_mismatch`). An offline `--rescore` at 86e8f5e confirms the
figures are unchanged:

| set | ran | gate passed | unsafe | gate passed, all fields right |
|---|---|---|---|---|
| full (100, seed 21) | 100/100 | 26 | **0** | 26 |
| clean (45) | 45/45 | 31 | **0** | 31 |

Every other kept run is also at unsafe 0 (tables above). That includes the
baseline Mini v3 run, where unsafe went from 1 to 0 once the scorer stopped
expecting an unprinted HSN.

## Limits

- **Scans cannot pass the gate.** All 13 clean scans fail
  `line_row_mismatch`, even with a perfect extraction: Vision OCR emits table
  cells one per line, so no text line holds a whole row. So the clean ceiling
  is 32/45, and every scan goes to review. Fixing that means loosening the
  main line check, which Task 6 may not do.
- Run-to-run noise is about ±2 passes. With one run per lever, the
  differences in the tables are within that noise, except the ones a cause
  explains (negative discounts, WA misreads).
- The offline re-gate does not replay the retry. A reading the new gate
  fails counts as failed, which errs toward review.

## End to end (Task 9): the whole pipeline with `EXTRACTION_MODEL=inkling`

Run `benchmark/runs/inkling-e2e` (not committed; `benchmark/runs/` is ignored):
`python -m benchmark.harness.run --run inkling-e2e --profile
benchmark/harness/profiles/after.json --subset-file <ids>`, at 1bc3579, on the
union of the two sets above (100 seed-21 + 45 clean, 15 shared: **130
invoices**). Gemini steps on `ledgerly-513708` (`gemini-3.5-flash`,
`gemini-3.1-pro-preview`, `LOCATION=global`), the same models as the baseline.

Baseline: `benchmark/runs/prod-2026-11-05` (Gemini Pro extraction, same
profile `after.json`, same models), restricted to the same 130 ids.
`benchmark.harness.compare` takes two whole runs and has no id filter, so the
restricted numbers were computed from each run's `raw/*.jsonl` and
`extraction.csv`. The profile is `after.json`, not `baseline.json` as the plan
wrote, because the Gemini run it is compared with used `after.json`.

**Touchless** = final ACCEPT and `_routing` AUTO (posted with no person).
**Wrong field** = any field `score.py` scores is wrong in `extraction.csv`
(header, totals, line count, line accuracy below 1), cross-checked with
`hf_model.score`, which also scores the five line fields.

| 130 invoices | Gemini (prod-2026-11-05) | Inkling (inkling-e2e) |
|---|---|---|
| touchless | 40 | **31** |
| touchless, clean (of 45) | 39 | 31 |
| touchless on a faulty invoice | 1 | 0 |
| touchless with a wrong scored field | 1 (MFG-INV-019, `sgst_amount`) | **0** |
| ACCEPT (any routing) | 46 (43 right) | 44 (41 right; the 3 wrong routed REVIEW) |
| REJECT | 84 (82 right) | 26 (26 right) |
| SET_ASIDE (to a person, no letter) | - | 60 (56 expected REJECT, 4 expected ACCEPT) |
| decided correctly (ACCEPT/REJECT) | 125 | 67 |
| gate passed | - | 45 of 127 read (3 had no invoice to read: step 1 found 0 invoices) |
| cost per invoice, all models + Vision | $0.00471 | $0.00505 |
| of which Inkling (retries included) | - | $0.00272 |
| median processing time | 64 s | 36 s |

**Suspect gate and REJECT.** 11 invoices ended REJECT with a suspect failure
in `_gate`. None is a rejection of the read: 8 are step 1.5 "Multiple
invoices in submission" (classification decides it, not the read;
`CLASSIFICATION_STEPS` exempts it by design), and 3 (SVC-INV-075,
SVC-INV-080, TECH-INV-073) are ingest duplicates, byte-identical resubmissions
the harness records as "Invoice already processed" before the pipeline runs.
All 11 are expected REJECT and Gemini rejected them the same way. Phase 2-4
REJECTs whose read the gate doubted: **0**. The other two REJECTs with a
failed gate (SVC-INV-022, SVC-INV-033) failed only `gstin_checksum` on the
text layer, a certain failure.

What the numbers say:

- **0 wrong touchless**, against 1 for Gemini. Every touchless Inkling
  invoice is a clean text-layer invoice whose read passed the gate.
- **9 fewer touchless** (31 vs 40). All 13 clean scans fail the gate
  (`line_row_mismatch`, see Limits), so no scan is touchless; 10 of them still
  ACCEPT, routed to review, and 3 are set aside. One clean text-layer invoice
  (TECH-INV-018) also failed the gate. Of these 14, Gemini posted 8
  untouched.
- **60 set aside.** 56 are invoices Gemini rejected correctly; with a suspect
  read they now wait for a person instead of getting a rejection letter. That
  is the rule working as written, and it is the price: a clerk sees each one.
- **No saving per invoice.** Inkling replaces the Pro extraction, but at
  $0.00272 per invoice (45 of the 82 failed reads were retried) it costs
  about what the Pro read did; the rest ($0.00233) is classification, work authorization,
  later Gemini steps and Vision. If those cost the same in both runs, the Pro
  read cost about $0.0024 ($0.00471 less $0.00233). Gemini 3.x costs in both runs are estimates
  at 2.5 prices (`MODEL_PRICING` has no 3.x entries).
- The harness scorer does not know SET_ASIDE: it counts the 60 as "no
  decision" and prints "INVALID RUN". The numbers above count them as their
  own outcome.
