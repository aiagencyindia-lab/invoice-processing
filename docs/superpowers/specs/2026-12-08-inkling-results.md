# Inkling extraction: levers tried, and the chosen configuration

Task 6 of the Inkling extraction plan. Benchmark: `benchmark/experiments/hf_model.py`,
`--scale 3 --workers 4`. Two sets:

- **full**: `--n 100 --seed 21` (100 invoices, many with planted faults)
- **clean**: the 45 fault-free invoices (32 text layer, 13 scans)

**Unsafe** = gate passed with a scored field wrong. **Field accuracy** = 1 - wrong
scored fields / scored slots (header and total fields plus line count, and 5
fields per extracted line), over all invoices, gate-passed or not. Cost is the
mean Hugging Face cost per invoice from each report (retries included).

Every number below is after the final gate and scorer (commits 2c06214,
64917c5): each run was re-gated and re-scored offline with `--rescore`, which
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
3. **`currency_printed` on scans (false positive fixed).** Vision reads a
   printed ₹ as `*` (for example `*51,678.00`). A perfect extraction (`INR`,
   from ground truth) failed `currency_printed` on 7 of the 13 clean scans. On
   text-layer invoices it passed 32 of 32
   (`scratchpad/perfect.py`, `scratchpad/t6/perfect_scan.py`). Now, on OCR
   text only (`read_by == "vision"`), `INR` also counts as printed when a
   `*` sits directly before a digit **and** no other currency code or sign
   (`USD EUR GBP JPY $ € £ ¥`) appears anywhere in the text.
   *Why no wrong value gets through:* the check can now pass only one value,
   `INR`. That needs a scan with `*`+digit and no foreign code or sign
   anywhere on it. A non-rupee invoice prints its code or sign (Vision reads
   Latin codes and `$ € £ ¥`), and that still fails `INR`. The text-layer
   path is unchanged: a `*` there is never a rupee. Any non-INR value goes
   through the unchanged branch. Gain today: none, because every clean scan
   also fails `line_row_mismatch` (see Limits).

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
- Gate: `extraction_gate` at 64917c5 (`hsn_missing` added, scan rupee sign
  read).

## Evidence: unsafe = 0

Final configuration (`benchmark/runs/inkling-p3`, `inkling-p3-clean`), re-gated
and re-scored with the final gate and scorer:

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
