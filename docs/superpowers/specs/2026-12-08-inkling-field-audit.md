# Inkling extraction: field-by-step audit

Date: 2026-12-08. Task 3 of the Inkling extraction plan. Document only; no code changed.

## Purpose

If the extraction gate passes, the pipeline runs as today, including automatic
rejections. That is safe only if the gate checks every extraction field a
rejecting step reads. This audit lists each step that can reject, the fields it
reads, and how the gate covers them. Task 4 implements the "add check" rules
(section "Add-check rules") and the `UNCHECKABLE_STEPS` set (end of this file).

Source: `invoice_processing/shared_libraries/acting/general_invoice_agent.py`
(Phase1ValidatorAgent to Phase4ValidatorAgent) and the helpers they call:
`po_matching.py`, `wa_matching.py`, `vendor_master.py`, `duplicates.py`,
`tax_ids.py`, `confidence.py` (`charges_and_lines`, `line_discount`),
`extraction_cleanup.py`. `_settle()` rejects on `passed is False and not
informational`.

## Steps left out (cannot reject)

| step | why |
|---|---|
| 2.3 three-way match | `informational: True`; holds for review, never rejects |
| 3.4 bank details | `informational: True`; holds for review, never rejects |
| 4.1 total = subtotal + tax | `informational: True` (the code says so; rejection is 4.2's job) |

## What "covered" means today

`extraction_gate.check` covers, for fields that are **present**:

- `invoice_number`, `po_number`, `work_authorization_reference`, `vendor_tax_id`, `customer_tax_id`: printed in text (`not_printed`); both tax ids also GSTIN checksum (`gstin_checksum`).
- `invoice_total_inc_tax`, `cgst_amount`, `sgst_amount`, `igst_amount`, each line `amount_ex_tax`: printed as an amount (`not_printed`).
- `tax_amount`, `invoice_total_ex_tax`, `round_off`, `discount`, `other_charges[].amount`: by arithmetic only (`tax_parts`, `total_parts`, `lines_subtotal`).
- `document_type`, `invoice_count`, `line_items` non-empty (stops).

It does **not** look at: `vendor_name`, `customer_name`, `invoice_date`, `currency`,
`place_of_supply`, `subtotal`, `project`, `service_period_*`, any line field except
`amount_ex_tax` (`description`, `quantity`, `unit`, `unit_price`, `hsn_sac`,
`tax_rate`, `line_discount`, `line_discount_pct`, `has_discount`), or
`other_charges[].tax_rate`. It also never notices a value that is **missing but
printed** (a null where the invoice shows a value), which is what three steps
below reject on.

## Audit table

Status words: **covered** (existing gate code), **add check: Rn** (rule in the
list below), **cannot check**, **not extraction-driven** (reject depends only on
non-extraction data or step-1 classification; keeps rejecting). Where a step
reads both covered and uncovered fields, the status names the missing rules and
the notes name what is already covered. "When active" is the config that turns
the step on.

| step | what it rejects | extraction fields read | status | notes |
|---|---|---|---|---|
| 1.1 | Document is not a payable tax invoice (receipt, quotation, credit note...), or extraction failed | none from the invoice. Reads classifier `document_type` (in `NON_PAYABLE_TYPES`) and `extraction_failed` | not extraction-driven | Step-1 classification (Flash / Decision 1). Inkling's own `document_type` is read by no step; the gate's `not_tax_invoice` only compares it. An unusable Inkling reply must become a suspect gate failure, not `extraction_failed` (spec). |
| 1.2 | Invoice addressed to a different company | `customer_name` (folded substring vs tenant `organization_names`); `customer_tax_id` (vs tenant `organization_tax_ids`, only when the checksum is valid) | cannot check | `customer_tax_id`: covered (printed + checksum), plus R2 not needed (omission only skips the comparison). `customer_name`: R3 and R14 make sure it is copied faithfully and sits with the customer GSTIN, but no code can tell bill-to from ship-to/consignee, and Indian invoices often print both with different GSTINs and names. A wrong pick is printed, valid and rejected. Compared against tenant config, not master data. |
| 1.3 | Missing tax id, date or vendor; or a Bill of Supply (when `require_tax_breakup`) | `vendor_tax_id`, `invoice_date`, `vendor_name` (presence only). Classifier `document_type` for the Bill of Supply branch (not extraction-driven) | add check: R1, R3 (`vendor_name`), R4 (`invoice_date`), R2 (`vendor_tax_id`) | `vendor_tax_id` printed/checksum already covered. A null from Inkling for a field the invoice prints is a false reject today and the gate cannot see it. Inkling returns omitted keys as None, so `vendor_name` None fails `has_vendor`. |
| 1.4 | Work authorization missing, not ours, issued to another vendor, or not active | `work_authorization_reference` (vs WA master), `vendor_name` (vs WA master vendor, and vendor master `kind`), line `description` (legacy path: work type vs `waf_exempt_work_types`). Classifier `waf_count` (not extraction-driven) | add check: R2 (`work_authorization_reference`), R13, R3 (`vendor_name`), R5 (`description`) | When active: `require_work_authorization` (default false). Reference printed already covered; an omitted reference gives `no_reference` reject. Compared against tenant WA master and vendor master. Work type is derived by keyword from descriptions, so a faithful description is enough. |
| 1.5 | More than one invoice in the file | none. Reads classifier `invoice_count` | not extraction-driven | Step-1 classification. Gate's `more_than_one_invoice` compares Inkling's count only. |
| 2.1 | Charges not itemized: no line with both `quantity` and `unit_price`, or a single "1 lot" line | `line_items[].quantity`, `unit_price`, `unit`, `amount_ex_tax`; `other_charges`, `subtotal`, `invoice_total_ex_tax` (through `charges_and_lines` dedupe) | add check: R7, R5 (`quantity`, `unit_price`, `unit`), R8 | `amount_ex_tax` covered. The reject fires whenever Inkling leaves `quantity` or `unit_price` null or says `unit` is "lot", so those must be verified, not just present. |
| 2.2 | PO missing, not found, other vendor, other customer, outside validity, currency mismatch, closed, quantity/price vs order, over-billed, exceeds remaining | `po_number`; `vendor_name`; `customer_name`; `invoice_date`; `currency`; `line_items[0].quantity`, `unit_price`; `invoice_total_ex_tax` or `invoice_total_inc_tax` (by PO `amount_basis`) | add check: R2 (`po_number`), R13, R3 (`vendor_name`, `customer_name`), R4 (`invoice_date`), R12, R5 (first line), R15. Outcomes `other_customer` and `vendor_mismatch`: cannot check (in `UNCHECKABLE_STEPS`) | When active: `require_purchase_order` or a `po_number` present. Compared against the PO book (tenant data). Covered: `po_number` printed, both totals (printed + arithmetic). Only the first line is compared, so line order matters (R15). Outcomes `other_customer` (`customer_name` role, as 1.2) and `vendor_mismatch` (`vendor_name` may be a trade or logo name, not the legal one) are in `UNCHECKABLE_STEPS`. |
| 3.1 | Duplicate: same vendor and same (or normalised) invoice number as a prior case | `invoice_number`, `vendor_tax_id` (authoritative when both sides have one), `vendor_name` (fallback). `invoice_date`, `invoice_total_inc_tax` only feed the fuzzy tier, which never rejects | add check: R13 (`invoice_number` whole token), R3 (`vendor_name`), R2 (`vendor_tax_id`) | When active: `duplicate_check_enabled` (default true). Compared against prior invoices (tenant). `invoice_number` and `vendor_tax_id` printed already covered, but the printed test is a substring test, so a truncated number ("0042" from "INV-0042") passes it; R13 closes that. |
| 3.2 | Tax id fails checksum, or is not the id the vendor master holds for this vendor name | `vendor_tax_id` (checksum via `clean_extraction`), `vendor_name` (master lookup by normalised name) | add check: R3 (`vendor_name`)  (not for `unknown_vendor`), R2 (`vendor_tax_id`). Outcome `unknown_vendor`: cannot check (in `UNCHECKABLE_STEPS`) | Checksum part when `validate_tax_id_checksum` (default true). Covered: `vendor_tax_id` printed and `gstin_checksum`. Master part compared against vendor master (tenant): a copied-but-truncated or brand-only name gives `unknown_vendor`; R3 requires the name to be bounded as printed. `NO_TAX_ID` outcome is the omission case (R2). |
| 3.3 | Invoice dated in the future | `invoice_date` | add check: R4 | Compared with the reference date. A misread year (2026 read as 2062) rejects; the date is not covered at all today. |
| 4.2 | Lines do not add up to the subtotal, or a line is not quantity x price - discount (within line tolerance, default 1.00) | `line_items[].amount_ex_tax`, `quantity`, `unit_price`, `line_discount`, `line_discount_pct`, `has_discount`; `subtotal` (else `invoice_total_ex_tax`); `other_charges` | add check: R5, R6, R8 | Covered: `amount_ex_tax` printed; `lines_subtotal` compares against `invoice_total_ex_tax` minus charges, but 4.2 compares against `subtotal` when it is set, so a wrong `subtotal` passes the gate and rejects. A discount wrongly read as none shows up in R6 because R6 uses the same discount reading. |
| 4.3 | Invoice outside its work authorization: hours, rate, project or service period | `project`; `service_period_start`, `service_period_end`; line `unit`, `quantity`, `unit_price`, `description` (hours and rate); `work_authorization_reference`, `vendor_name` (through the 1.4 match). Legacy path: `description`, `quantity`, plus Pro-read WAF hours | add check: R3 (`project`), R4 (service period), R5 (`unit`, `quantity`, `unit_price`, `description`), R13, R3 (`vendor_name`) | When active: `require_work_authorization` (default false). Compared against tenant WA master. WAF fields come from `_extract_waf` (stays on Pro), not Inkling. Reference printed already covered. |
| 4.4 | Tax amount does not match statutory rate per line, or CGST/SGST/IGST split does not match place of supply | `tax_amount` (else sum of `cgst_amount`, `sgst_amount`, `igst_amount`); `invoice_total_ex_tax`, `subtotal`, `discount`; `other_charges`; line `amount_ex_tax`, `hsn_sac`, `tax_rate`; `currency` (fallback rate); `place_of_supply`; `vendor_tax_id` (state code) | add check: R5 (`hsn_sac`, `tax_rate`), R8, R9, R10, R11, R12 | Covered: `tax_amount`, `cgst_amount`, `sgst_amount`, `igst_amount`, `invoice_total_ex_tax` (printed and `tax_parts`, `total_parts`). If no line carries `hsn_sac` or `tax_rate`, 4.4 falls back to `currency` default rate (tenant config default 10%), so an Inkling omission rejects a correct invoice (R10). `tax_rates_by_hsn` (tenant table) overrides `tax_rate` by `hsn_sac`, so `hsn_sac` must be faithful. |

## Add-check rules for Task 4

All are suspect (`certain=False`) except where noted. Use the step ids and field
names exactly. Each rule is one `GateFailure` code. Fields are
`InvoiceExtraction` keys; "line" means each element of `line_items`.

1. **R1 `required_missing`**: `vendor_tax_id`, `invoice_date`, `vendor_name` each present and not `"UNKNOWN"`. Steps: 1.3.
2. **R2 `omitted_but_printed`**: a field is null/empty while the text shows one. `vendor_tax_id`: any GSTIN-shaped token (`\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b`) in the text. `po_number`: one of `PO_LABELS` followed by a value. `work_authorization_reference`: one of `WA_LABELS` followed by a value. `PO_LABELS` (`P.O.`, `PO`, `Purchase Order`, `Order No`) and `WA_LABELS` (`Work Authori[sz]ation`, `WA`, `Work Order`, `WO`) are one shared constant list each, used by R2 and R13 alike. Steps: 1.3, 1.4, 2.2, 3.1, 3.2.
3. **R3 `name_not_printed`**: `vendor_name`, `customer_name`, `project` printed in the text after folding to letters and digits only (as `_fold_name` does, so "M/s" and punctuation do not matter) and bounded as printed (the match starts at a line start or after a delimiter, and does not stop mid-word). The boundary test needs the raw text, so Task 4 must keep a map from each folded position back to the raw text and must not fold the text first and then look for boundaries. A bare substring is not enough: a brand name that is a prefix of the legal name must fail. Steps: 1.3, 1.4, 2.2, 3.1, 3.2, 4.3.
4. **R4 `date_not_printed`**: `invoice_date`, `service_period_start`, `service_period_end` each equal the ISO form of some date token in the text. Accepted token forms: ISO `yyyy-mm-dd`, and day-first `dd/mm/yyyy`, `dd-mm-yyyy`, `dd Mon yyyy`, `Mon dd, yyyy`, with 2-digit years. No match is a failure. Steps: 2.2, 3.3, 4.3.
5. **R5 `line_not_printed`**: per line, `quantity` and `unit_price` printed as numbers (allow up to 4 decimals and no trailing zeros), `hsn_sac` printed as a whole digit token, `description` printed after letter/digit folding, `unit` present in the text after an alias map (hrs/hr/hours/hour, nos/no, lot/lots...), `line_discount_pct` printed as a percentage and `line_discount` as an amount. Only values that are not null are tested. Steps: 1.4, 2.1, 2.2, 4.2, 4.3, 4.4.
6. **R6 `line_arithmetic`**: per line with `quantity`, `unit_price`, `amount_ex_tax` all set, `quantity x unit_price - discount` is within 1 of `amount_ex_tax`. Discount comes from `confidence.line_discount` (the function 4.2 uses); skip a line it reports as not quantifiable. Steps: 4.2.
7. **R7 `not_itemized`**: after `confidence.charges_and_lines`, at least one line has both `quantity` and `unit_price`, and the invoice is not one line of 1 lot/job (the `_itemized` test, `_LUMP_SUM_UNITS`). Steps: 2.1.
8. **R8 `subtotal_parts`**: always check the line sum (after `confidence.charges_and_lines`) against the same base 4.2 picks: `subtotal` if it is set, otherwise `invoice_total_ex_tax`, within 4.2's tolerance (`line_sum_tolerance`, default 1.00). Do not allow for the invoice discount in this comparison: the existing `lines_subtotal` does (`base - discount`), and on a discounted invoice with a null `subtotal` it passes where 4.2 rejects. Where the gate's own formula nets `other_charges` out of the base, do the same here. In addition: when `subtotal` is set it is printed as an amount and `subtotal - discount` is within 1.5 of `invoice_total_ex_tax`; `discount` and each `other_charges[].amount` are printed as amounts. Steps: 2.1, 4.2, 4.4.
9. **R9 `tax_rate_slab`**: each line `tax_rate` and each `other_charges[].tax_rate`, when set, is in {0, 0.0025, 0.03, 0.05, 0.12, 0.18, 0.28, 0.40}. Steps: 4.4.
10. **R10 `tax_rate_basis`**: the gate gets no tenant config, so it cannot know the tenant's `tax_rates_by_hsn` table. (a) `line_rate_missing`: a taxable line (one with `amount_ex_tax` that is not zero) with no `tax_rate` is a suspect failure, whenever the text contains a `%` or an HSN/SAC label. (b) For lines that have a `tax_rate` only, expected tax (per line `amount_ex_tax x share x tax_rate`, same share rule as `_expected_tax`) is within `max(1.00, 0.2% of expected)` of `tax_amount` (or the sum of the three components when `tax_amount` is null). (c) `hsn_missing`: a line with no `hsn_sac` is a suspect failure whenever the text contains an HSN/SAC label (4.4's `tax_rates_by_hsn` reads it; a null would hide a printed code). Steps: 4.4.
11. **R11 `place_of_supply_split`**: take the state code exactly as `_components_consistent` does: the first two digits found anywhere in `place_of_supply` (`"".join(ch for ch in place if ch.isdigit())[:2]`). When there is one, it is printed in the text, and the CGST/SGST vs IGST split agrees with it and with the `vendor_tax_id` state code as `_components_consistent` does (intra-state: no IGST and CGST equals SGST within 0.02; inter-state: IGST only). There is no comparison with the `customer_tax_id` state code: a ship-to in another state is normal and `GateFailure` has no informational level. Steps: 4.4.
12. **R12 `currency_printed`**: runs on the raw text, not `flat()` (which strips the rupee sign). `currency` agrees with the text: `INR` needs `INR`, the rupee sign or `\bRs\b` (word boundaries, case-insensitive) printed; any other code needs that code or its symbol printed. A null currency passes. On OCR text (`read_by == "vision"`) only, `INR` is also seen when a `*` sits directly before a digit (Vision reads a printed ₹ as `*`) and no other currency code or sign (`USD`, `EUR`, `GBP`, `JPY`, `$`, `€`, `£`, `¥`) is printed anywhere. Steps: 2.2, 4.4.
13. **R13 `identifier_token`**: `invoice_number`, `po_number`, `work_authorization_reference` must equal a token, or a run of consecutive tokens, of the text. Tokens are the whitespace-separated pieces of the text, after the same whitespace handling as `printed()`, with only `:`, `#`, `,` and `.` stripped from their ends. So "0042" does not match inside "INV-0042" (the `-` is not stripped), while "INV-0042:" matches "INV-0042". `po_number` and `work_authorization_reference` also follow a label from the shared `PO_LABELS` / `WA_LABELS` lists (see R2) within about 40 characters. Steps: 1.4, 2.2, 3.1, 4.3.
14. **R14 `party_anchor`**: `vendor_tax_id` differs from `customer_tax_id`; `vendor_name` is printed within about 300 characters of `vendor_tax_id`, and `customer_name` within about 300 of `customer_tax_id` (skip a pair when its tax id is null). A proxy for role, not a proof: it stops a swapped GSTIN and a name taken from another block, not a bill-to vs ship-to choice, and not a trade or logo name printed next to the GSTIN. It is not relied on for the outcomes in `UNCHECKABLE_STEPS`. Steps: 1.2, 2.2, 3.2.
15. **R15 `line_order`**: `line_items[0]` is the first line printed (first-occurrence position of each line's description in the text is non-decreasing). Steps: 2.2.

## `UNCHECKABLE_STEPS`

```python
UNCHECKABLE_STEPS = {"1.2", "2.2:other_customer", "2.2:vendor_mismatch", "3.2:unknown_vendor", "1.4:other_vendor"}
```

Form: a bare step id (`"1.2"`) matches every outcome of that step; `"step:outcome"`
matches only a validation entry whose `step` equals the step and whose `outcome`
key equals the outcome. Task 4 matches with `entry["step"]` and
`entry.get("outcome")`, for example `entry["step"] in S or f'{entry["step"]}:{entry.get("outcome")}' in S`.

- `2.2`: `po_matching.to_validation` sets `"outcome": result.outcome`, so the values are `other_customer` and `vendor_mismatch`.
- `1.4`: when a WA master is loaded, the entry carries `"outcome": match.outcome`, and `wa_matching.OTHER_VENDOR == "other_vendor"`, so `entry["step"] == "1.4"` and `entry.get("outcome") == "other_vendor"` match. The legacy no-master branch has no `outcome` key and is unaffected.
- `3.2`: the entry built in `Phase3ValidatorAgent` carries `"outcome": match.outcome`, the `VendorMatch.outcome` from `vendor_master.py` (`unknown_vendor`, `tax_id_mismatch`, `no_tax_id`, `matched`, `not_configured`). Note that a checksum failure alone has outcome `matched` or `not_configured`, so `3.2:unknown_vendor` does not catch it; checksum failures stay with the gate's `gstin_checksum` stop.

Why each:

- `1.2`: rests on which printed party is the buyer (`customer_name`, and the `customer_tax_id` compared with the tenant's ids). Both can pass every check while being the ship-to, not the bill-to.
- `2.2:other_customer`: the same `customer_name` role.
- `2.2:vendor_mismatch`, `3.2:unknown_vendor`, `1.4:other_vendor` (by ruling): Inkling may copy a trade or logo name instead of the legal name, and R3 and R14 cannot tell the two apart (both are printed, and a logo name sits next to the GSTIN). The R14 proxy is not relied on for these outcomes.

Accepted residual risk (by ruling): the `vendor_name` fallback in 3.1. A duplicate also needs the invoice number to match, and R13 is token-exact, so a misread name mostly causes a missed duplicate on an invoice with no GSTIN. The Task 9 benchmark will watch for this.

## Consequence on Inkling

R1 and R7 repeat the step's own reject test, so when the gate passes, the step cannot fail, and when it would fail, the gate fails first and the case goes to review. R6, R8, R10(b) and R11 do the same for the arithmetic parts of 4.2 and 4.4. Steps that still auto-reject when Inkling extracted the invoice:

| step | auto-rejects on Inkling when | review-only when |
|---|---|---|
| 1.1 | always (classifier) | never |
| 1.2 | never | any reject |
| 1.3 | only the Bill of Supply branch (classifier `document_type`, `require_tax_breakup`) | a missing tax id, date or vendor (R1) |
| 1.4 | the reference is printed and labelled and not in the WA master, or the authorization is not active (`not_found`, `expired`) | an omitted reference (R2); `other_vendor` |
| 1.5 | always (classifier) | never |
| 2.1 | never | not itemized (R7 fails first) |
| 2.2 | `no_po_on_invoice` (PO genuinely absent), `po_not_found`, `outside_validity`, `currency_mismatch`, `po_closed`, `quantity_exceeded`, `price_mismatch`, `over_billed`, `exceeds_remaining` | `other_customer`, `vendor_mismatch` |
| 3.1 | exact or normalised duplicate on printed, whole-token `invoice_number` | never |
| 3.2 | `tax_id_mismatch`, `no_tax_id` (genuinely absent), and a checksum failure the gate marks certain (text-layer GSTIN) | `unknown_vendor`; a checksum failure on an OCR read (suspect) |
| 3.3 | a printed future date | never |
| 4.2 | never, except a line the gate cannot see (a line whose discount is unreadable is skipped by both) | line sum or line product does not reconcile (R6, R8) |
| 4.3 | hours, rate, project or period outside the authorization, from printed values | never |
| 4.4 | a tax figure that disagrees with a tenant `tax_rates_by_hsn` override of a printed rate; the tenant's own tolerances differing from the gate's | tax does not match the line rates (R10), a wrong split (R11), a missing line rate (`line_rate_missing`) |

## Counts

Rejecting steps: 13 (1.1 to 1.5, 2.1, 2.2, 3.1 to 3.3, 4.2 to 4.4).
Not extraction-driven 2 (1.1, 1.5); cannot check 1 whole step (1.2) plus 4 outcomes (2.2:other_customer, 2.2:vendor_mismatch, 3.2:unknown_vendor, 1.4:other_vendor); add check 10
(1.3, 1.4, 2.1, 2.2, 3.1, 3.2, 3.3, 4.2, 4.3, 4.4); covered outright 0.
