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
from datetime import date

from invoice_processing import confidence, tax_ids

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
# Steps (or "step:outcome") whose reject rests on something the gate cannot
# check: which printed party is the buyer, or a trade name vs the legal one.
# See docs/superpowers/specs/2026-12-08-inkling-field-audit.md.
UNCHECKABLE_STEPS: frozenset[str] = frozenset(
    {
        "1.2",
        "2.2:other_customer",
        "2.2:vendor_mismatch",
        "3.2:unknown_vendor",
        "1.4:other_vendor",
    }
)
# Regex fragments, shared by "omitted but printed" and "identifier token".
PO_LABELS = (r"P\.\s?O\.?", r"PO", r"Purchase\s+Order", r"Order\s+No")
WA_LABELS = (r"Work\s+Authori[sz]ation", r"WA", r"Work\s+Order", r"WO")
GSTIN_SHAPE = r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b"
TAX_SLABS = (0, 0.0025, 0.03, 0.05, 0.12, 0.18, 0.28, 0.40)
LINE_TOLERANCE = (
    1.00  # 4.2's `line_sum_tolerance` default; the gate has no config
)
# Copied from general_invoice_agent (importing it would be circular once the
# agent imports this module).
_LUMP_SUM_UNITS = {"lot", "lots", "ls", "l/s", "lump sum", "lumpsum", "job"}
_UNIT_ALIASES = [
    {"hr", "hrs", "hour", "hours"},
    {"no", "nos", "number", "numbers"},
    {"lot", "lots"},
    {"pc", "pcs", "piece", "pieces"},
    {"day", "days"},
    {"month", "months"},
    {"kg", "kgs"},
]
_CURRENCY_SIGNS = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}
_MONTHS = (
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
)
_MON = r"(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?"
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


def _whole_gstin(value, ft: str) -> bool:
    """Is `value` GSTIN-shaped (GSTIN_SHAPE, so not any 15-character token such
    as an e-invoice Ack No) and printed whole, not inside a longer run of
    letters and digits?"""
    v = str(value).strip().upper()
    return bool(
        re.fullmatch(GSTIN_SHAPE, v)
        and re.search(rf"(?<![A-Z0-9]){re.escape(v)}(?![A-Z0-9])", ft)
    )


def is_uncheckable(entry: dict) -> bool:
    """Does this validation entry's reject rest on something the gate cannot
    check? Then a gate pass does not make the reject trustworthy."""
    step = entry["step"]
    return (
        step in UNCHECKABLE_STEPS
        or f"{step}:{entry.get('outcome')}" in UNCHECKABLE_STEPS
    )


def _labels(labels: tuple[str, ...]) -> str:
    return rf"(?<![A-Za-z0-9])(?:{'|'.join(labels)})(?![A-Za-z0-9])"


def _num_printed(value, ft: str) -> bool:
    """A quantity or rate: as an amount, or with up to 4 decimals and no
    trailing zeros."""
    a = _num(value)
    if a is None or abs(round(a, 4) - a) > 1e-9:
        return False
    f = f"{a:.4f}".rstrip("0").rstrip(".")
    return printed(a, ft, True) or bool(
        re.search(rf"(?<![\d.]){re.escape(f)}(?!\d)", ft)
    )


def _pct_printed(value, ft: str) -> bool:
    a = _num(value)
    if a is None:
        return False
    p = round(a * 100, 6)
    forms = {f"{p:.4f}".rstrip("0").rstrip("."), f"{p:.2f}", f"{p:.1f}"}
    return any(re.search(rf"(?<![\d.]){re.escape(f)}\s*%", ft) for f in forms)


def _fold(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, lower-cased (as `_fold_name`), with each
    folded character's position in the raw text."""
    pos = [i for i, c in enumerate(text) if c.isalnum()]
    return "".join(text[i].lower() for i in pos), pos


def _edge(gap: str, neighbour: str) -> bool:
    """A name may end here: text edge, line edge, punctuation, or a column
    gap (tab or 2+ spaces)."""
    return (
        not neighbour or not neighbour.isalnum() or "\t" in gap or len(gap) >= 2
    )


# After a name: what follows says the name was cut. A legal-form word, on the
# same line or the next ("Acme Industries" of "Acme Industries Pvt Ltd"), or
# a connector and a word on the same line ("Sharma" of "Sharma & Sons").
_LEGAL_FORM_NEXT = re.compile(
    r"[ \t]*\n?[ \t]*(?:PVT|PRIVATE|LTD|LIMITED|LLP|INC|CO|CORPORATION)\.?"
    r"(?![A-Za-z0-9-])"
    r"|[ \t]*(?:&|AND)[ \t]+[A-Za-z]",
    re.I,
)
# The document title, sharing a text line with a name: after the name and
# one space, to the end of the line ("Acme Pvt Ltd TAX INVOICE"), or from the
# start of the line, before one space and the name ("Tax Invoice / Bill Acme
# Pvt Ltd").
_TITLE = r"(?:(?:TAX |GST )?INVOICE(?: / BILL)?|BILL OF SUPPLY)"
_TITLE_NEXT = re.compile(rf" {_TITLE}[ \t]*(?:\n|$)", re.I)
_TITLE_BEFORE = re.compile(rf"(?:^|\n)[ \t]*{_TITLE} $", re.I)


def _name_spans(
    value, text: str, folded, labels: tuple[str, ...] = ()
) -> list[tuple[int, int]]:
    """Raw-text spans where `value` is printed whole, as a name.

    One printing must have both edges. A PDF's text layer joins columns with
    one space, so beside `_edge` it may start after one of `labels` or after
    the document title, and end before the document title or before a whole
    repeat of itself (Bill To and Ship To on one line). No spans at all when any printing is followed by a legal-form word:
    the value is then a name cut short."""
    ftxt, pos = folded
    want, _ = _fold(str(value))
    found, k = [], ftxt.find(want) if want else -1
    while k >= 0:
        s, e = pos[k], pos[k + len(want) - 1] + 1
        if not text[:s].endswith("@"):  # an email domain is not a name
            found.append((s, e))
        k = ftxt.find(want, k + 1)
    spans, ends = [], set()  # ends: starts of printings that end whole
    for s, e in reversed(found):
        before, after = text[:s], text[e:]
        if _LEGAL_FORM_NEXT.match(after):
            return []
        lb, ra = before.rstrip(" \t"), after.lstrip(" \t")
        if (
            _edge(after[: len(after) - len(ra)], ra[:1])
            or _TITLE_NEXT.match(after)
            or (after[:1] == " " and e + 1 in ends)
        ):
            ends.add(s)
            word = lb.rsplit(None, 1)[-1:]
            if (
                _edge(before[len(lb) :], lb[-1:])
                or (bool(word) and word[0].upper() in labels)
                or _TITLE_BEFORE.search(before[-40:])
            ):
                spans.append((s, e))
    return spans[::-1]


def _number_re(value, digits: bool = False) -> str | None:
    """A bounded numeric token for `value`, in `printed`'s forms (on `flat`
    text) plus up to 4 decimals with no trailing zeros. `digits`: an exact
    digit string (HSN/SAC)."""
    if digits:
        v = str(value).strip()
        forms = {v} if v.isdigit() else set()
    else:
        a = _num(value)
        if a is None or abs(round(a, 4) - a) > 1e-9:
            return None
        forms = {f"{a:.2f}", f"{a:.1f}", f"{a:.4f}".rstrip("0").rstrip(".")}
        forms |= {str(int(a))} if a == int(a) else set()
    if not forms:
        return None
    alts = "|".join(re.escape(f) for f in forms)
    return rf"(?<![A-Za-z0-9.])(?:{alts})(?![A-Za-z0-9]|\.\d)"


# A `flat` text line that ends in a money figure (a row's amount, a total),
# or in one followed by a rate column ("1,000.00 18%").
_MONEY_END = re.compile(r"(?:^|\s)\d+\.\d{2}(?:\s+\d+(?:\.\d+)?%)?\s*$")
# A description cell wraps over this many text lines at most, beside the one
# that holds the numbers (a narrow column prints one or two words a line).
_MAX_WRAP = 6
_HEADER_WORD = re.compile(
    r"\b(?:DESCRIPTION|PARTICULARS|HSN|SAC|QTY|QUANTITY|RATE|PRICE|AMOUNT"
    r"|VALUE|TOTAL)\b"
)


def _is_header(line: str | None) -> bool:
    """A table header: 2+ column titles and no digits."""
    return (
        line is not None
        and not any(c.isdigit() for c in line)
        and len(set(_HEADER_WORD.findall(line))) >= 2
    )


def _row_matches(ln: dict, rows: list[str], index: int) -> bool:
    """Is this line printed as one row whose description cell EQUALS the
    extracted description (folded)? `rows`: the non-blank text lines, `flat`.

    One text line holds the numbers: hsn_sac, quantity and unit_price (those
    set) in that column order, then amount_ex_tax, each a bounded token. The
    cell is that line up to its first numeric column, plus up to `_MAX_WRAP` whole
    wrapped text lines before or after it. A leading serial number is skipped
    only when it equals `index` (1-based); otherwise it is part of the cell.
    The row must be whole, so a dropped wrapped line fails. The line after
    it must end in a money figure (two decimals: another row, a total) or
    start with the next serial. Without its serial, the line before must be a
    header, or end in a money figure and not start with this line's serial.
    A spec line such as "dia 25.5" or "Size 300 x 200 x 150" bounds nothing.
    Equality, not containment: a cut-short description never passes.
    """
    want = _fold(str(ln.get("description") or ""))[0]
    amount = _number_re(ln.get("amount_ex_tax"))
    if not want or amount is None:
        return False
    cols = []
    for key, digits in (
        ("hsn_sac", True),
        ("quantity", False),
        ("unit_price", False),
    ):
        if ln.get(key) is not None:
            pat = _number_re(ln[key], digits)
            if pat is None:
                return False
            cols.append(re.compile(pat))
    serial = re.compile(rf"\s*{index}[.)]?(?:\s+|$)")
    next_serial = re.compile(rf"\s*{index + 1}[.)]?(?:\s+|$)")
    for at, line in enumerate(rows):
        # Columns are matched right to left from the amount, so a number
        # inside the description ("Pipe 8471 grade", "Bolt 10 x 40") is not
        # taken for a column. Every way to place them must agree on where
        # the first column starts.
        firsts = set()
        for m in re.finditer(amount, line):
            end = m.start()
            for pat in reversed(cols):
                hits = list(pat.finditer(line, 0, end))
                if not hits:
                    break
                end = hits[-1].start()
            else:
                firsts.add(end)
        if len(firsts) != 1:
            continue
        # ponytail: all of a row's numbers must sit on one text line; a row
        # whose numbers wrap fails to review.
        head = line[: firsts.pop()]
        for before in range(_MAX_WRAP + 1):
            for after in range(_MAX_WRAP + 1 - before):
                lo, hi = at - before, at + after
                if lo < 0 or hi >= len(rows):
                    continue
                nxt = rows[hi + 1] if hi + 1 < len(rows) else None
                if nxt is not None and not (
                    _MONEY_END.search(nxt) or next_serial.match(nxt)
                ):
                    continue
                parts = [*rows[lo:at], head, *rows[at + 1 : hi + 1]]
                cell = "\n".join(parts)
                sm = serial.match(parts[0])
                if sm and _fold(cell[sm.end() :])[0] == want:
                    return True
                prev = rows[lo - 1] if lo else None
                bounded = (
                    prev is None
                    or _is_header(prev)
                    or bool(_MONEY_END.search(prev) and not serial.match(prev))
                )
                if bounded and _fold(cell)[0] == want:
                    return True
    return False


def _dates_in(text: str) -> set[str]:
    """Every date printed in the text, in ISO form. Numeric dates are read
    day first (Indian invoices); 2-digit years are 20yy."""
    t, found = text.upper(), set()

    def add(y, m, d):
        y = int(y) + (2000 if len(y) == 2 else 0)
        m = _MONTHS.index(m) + 1 if m in _MONTHS else int(m)
        try:
            found.add(date(y, m, int(d)).isoformat())
        except ValueError:
            pass

    yr = r"(\d{4}|\d{2})(?!\d)"
    for y, m, d in re.findall(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", t):
        add(y, m, d)
    for d, _, m, y in re.findall(
        rf"(?<!\d)(\d{{1,2}})([/.-])(\d{{1,2}})\2{yr}", t
    ):
        add(y, m, d)
    for d, m, y in re.findall(rf"(?<!\d)(\d{{1,2}})[\s-]*{_MON}[\s,-]*{yr}", t):
        add(y, m, d)
    for m, d, y in re.findall(
        rf"(?<![A-Z]){_MON}\s+(\d{{1,2}})(?!\d),?\s+{yr}", t
    ):
        add(y, m, d)
    return found


def _token_run(value, ft: str) -> bool:
    """Is `value` a whole token, or a run of consecutive tokens, of the text?
    Only `:#,.` are stripped from token ends, so "0042" is not in "INV-0042"."""
    want = re.sub(r"\s", "", str(value)).upper()
    toks = [t.strip(":#,.") for t in ft.split()]
    for i in range(len(toks)):
        acc = ""
        for t in toks[i:]:
            acc += t
            if acc == want:
                return True
            if len(acc) >= len(want):
                break
    return False


def _after_label(value, labels: tuple[str, ...], text: str) -> bool:
    chars = [re.escape(c) for c in re.sub(r"\s", "", str(value))]
    pattern = (
        _labels(labels)
        + r"[\s\S]{0,40}?(?<![A-Za-z0-9])"
        + r"\s*".join(chars)
        + r"(?![A-Za-z0-9])"
    )
    # A value that starts with its own label ("WA-A-2026-011") names itself:
    # a text layer can wrap the printed label around it ("Work WA-A-2026-011
    # ...", then "Authorization" on the next line).
    own = re.match(_labels(labels), str(value).strip(), re.I)
    return bool(own or re.search(pattern, text, re.I))


def _expected_tax(got: dict, lines: list, charges: list) -> float | None:
    """`general_invoice_agent._expected_tax` for lines that state a rate (no
    tenant table): each line on its share of the taxable amount, charges at
    their own rate or the highest line rate."""
    rates = [_num(ln.get("tax_rate")) for ln in lines]
    if all(r is None for r in rates):
        return None
    subtotal, taxable = got.get("subtotal"), got.get("invoice_total_ex_tax")
    if subtotal is not None:
        taxable = subtotal - (got.get("discount") or 0)
    share = (
        taxable / subtotal
        if subtotal and taxable is not None and subtotal > 0
        else 1.0
    )
    total = sum(
        _amt(ln, "amount_ex_tax") * share * r
        for ln, r in zip(lines, rates, strict=True)
        if r is not None
    )
    top = max(r for r in rates if r is not None)
    for c in charges:
        rate = _num(c.get("tax_rate"))
        total += _amt(c, "amount") * (top if rate is None else rate)
    return total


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
            if read_by == "pdfplumber" and not _whole_gstin(v, ft):
                # A piece of what the text layer prints (a dropped last
                # character, the embedded PAN, no state code) is our misread,
                # not the invoice's GSTIN: re-copy it, never reject on it.
                out.append(
                    GateFailure(
                        "gstin_partial",
                        f"{k}: copy the whole GSTIN exactly as printed",
                        False,
                    )
                )
                continue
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
    _audit_rules(got, text, ft, lines, out)
    return out


def _audit_rules(
    got: dict, text: str, ft: str, lines: list, out: list[GateFailure]
) -> None:
    """A check for every field a rejecting step reads (R1..R15 of
    docs/superpowers/specs/2026-12-08-inkling-field-audit.md). All suspect."""

    def fail(code: str, message: str) -> None:
        out.append(GateFailure(code, message, False))

    upper = text.upper()
    folded = _fold(text)
    po_re, wa_re = _labels(PO_LABELS), _labels(WA_LABELS)

    # R1: 1.3 rejects on these being absent.
    for k in ("vendor_tax_id", "invoice_date", "vendor_name"):
        v = got.get(k)
        if v is None or not str(v).strip() or str(v).strip() == "UNKNOWN":
            fail("required_missing", f"{k} is empty: copy it as printed")

    # R2: a null the invoice contradicts.
    value_after = r"[^\n]{0,40}?(?<![A-Z0-9])[A-Z0-9/\-]*\d"
    omitted = {
        "vendor_tax_id": re.search(GSTIN_SHAPE, upper),
        "po_number": re.search(po_re + value_after, text, re.I),
        "work_authorization_reference": re.search(
            wa_re + value_after, text, re.I
        ),
    }
    for k, seen in omitted.items():
        if seen and not str(got.get(k) or "").strip():
            fail(
                "omitted_but_printed",
                f"{k} is empty, but the invoice may print one: copy it as printed",
            )

    # R3: names printed whole, bounded as printed.
    spans = {}
    for k in ("vendor_name", "customer_name", "project"):
        v = got.get(k)
        if v is None or (k == "vendor_name" and str(v).strip() == "UNKNOWN"):
            continue
        spans[k] = _name_spans(
            v, text, folded, ("PROJECT",) if k == "project" else ()
        )
        if not spans[k]:
            fail(
                "name_not_printed",
                f"{k} {v!r}: copy the whole name exactly as printed",
            )

    # R4: dates printed.
    dates = _dates_in(text)
    for k in ("invoice_date", "service_period_start", "service_period_end"):
        v = got.get(k)
        if v and str(v).strip() not in dates:
            fail(
                "date_not_printed",
                f"{k} {v!r}: copy the date as printed, as YYYY-MM-DD",
            )

    # R5: line fields printed.
    for i, ln in enumerate(lines, 1):
        bad = []
        for f in ("quantity", "unit_price"):
            if ln.get(f) is not None and not _num_printed(ln[f], ft):
                bad.append(f)
        hsn = ln.get("hsn_sac")
        if hsn is not None and not (
            str(hsn).strip().isdigit()
            and re.search(rf"(?<!\d){re.escape(str(hsn).strip())}(?!\d)", ft)
        ):
            bad.append("hsn_sac")
        unit = ln.get("unit")
        if unit is not None:
            u = str(unit).strip().lower().rstrip(".")
            names = next((g for g in _UNIT_ALIASES if u in g), {u})
            if not u or not any(
                re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", text, re.I)
                for n in names
            ):
                bad.append("unit")
        if ln.get("line_discount_pct") is not None and not _pct_printed(
            ln["line_discount_pct"], ft
        ):
            bad.append("line_discount_pct")
        if _amt(ln, "line_discount") and not printed(
            ln["line_discount"], ft, True
        ):
            bad.append("line_discount")
        for f in bad:
            fail(
                "line_not_printed",
                f"line {i} {f} {ln.get(f)!r}: copy it exactly as printed",
            )

    # Ruling 12: each line is one printed row, columns in order.
    rows = [flat(r) for r in text.splitlines() if r.strip()]
    for i, ln in enumerate(lines, 1):
        if not _row_matches(ln, rows, i):
            fail(
                "line_row_mismatch",
                f"line {i} description, hsn_sac, quantity, unit_price and amount_ex_tax: copy each from the same printed row",
            )

    # R6: each line is quantity x price - discount, as 4.2 computes it.
    for i, ln in enumerate(lines, 1):
        q, p, a = (
            ln.get(f) for f in ("quantity", "unit_price", "amount_ex_tax")
        )
        if q is None or p is None or a is None:
            continue
        discount, readable = confidence.line_discount(ln, q, p)
        if readable and abs(q * p - discount - a) > LINE_TOLERANCE:
            fail(
                "line_arithmetic",
                f"line {i} quantity, unit_price, discount and amount_ex_tax: re-copy each as printed",
            )

    # R7: 2.1's itemization test.
    dedup, charges = confidence.charges_and_lines(got)
    priced = [
        ln
        for ln in dedup
        if ln.get("quantity") is not None and ln.get("unit_price") is not None
    ]
    lump = (
        len(dedup) == 1
        and str(dedup[0].get("unit") or "").strip().lower().rstrip(".")
        in _LUMP_SUM_UNITS
        and _num(dedup[0].get("quantity")) == 1
    )
    if lines and (not priced or lump):
        fail(
            "not_itemized",
            "line_items quantity, unit and unit_price: re-copy each as printed",
        )

    # R8: 4.2's line sum against 4.2's base (no allowance for the discount),
    # and the printed figures the base is made of.
    subtotal = got.get("subtotal")
    base = subtotal if subtotal is not None else got.get("invoice_total_ex_tax")
    charge_sum = sum(_amt(c, "amount") for c in charges)
    bad_parts = (
        abs(sum(_amt(ln, "amount_ex_tax") for ln in dedup) - (_num(base) or 0))
        > LINE_TOLERANCE
    )
    if subtotal is not None:
        bad_parts |= bool(_amt(got, "subtotal")) and not printed(
            subtotal, ft, True
        )
        bad_parts |= (
            abs(
                _amt(got, "subtotal")
                - _amt(got, "discount")
                + charge_sum
                - _amt(got, "invoice_total_ex_tax")
            )
            > 1.5
        )
    bad_parts |= bool(_amt(got, "discount")) and not printed(
        got["discount"], ft, True
    )
    bad_parts |= any(
        _amt(c, "amount") and not printed(c["amount"], ft, True)
        for c in got.get("other_charges") or []
    )
    if bad_parts:
        fail(
            "subtotal_parts",
            "subtotal, discount, other_charges, line_items and invoice_total_ex_tax: re-copy each as printed",
        )

    # R9: GST slabs.
    rated = [("line", i, ln) for i, ln in enumerate(lines, 1)] + [
        ("other charge", i, c)
        for i, c in enumerate(got.get("other_charges") or [], 1)
    ]
    for kind, i, row in rated:
        r = _num(row.get("tax_rate"))
        if row.get("tax_rate") is not None and (
            r is None or not any(abs(r - s) < 1e-9 for s in TAX_SLABS)
        ):
            fail(
                "tax_rate_slab",
                f"{kind} {i} tax_rate {row['tax_rate']!r}: copy the rate as printed, as a fraction (18% is 0.18)",
            )

    # R10: line rates (a) present when the invoice prints rates, (b) giving
    # the tax charged. (c) hsn_sac present when the invoice prints an HSN/SAC
    # label: a null there hides a printed code.
    hsn_label = re.search(r"\b(HSN|SAC)\b", upper)
    if "%" in text or hsn_label:
        for i, ln in enumerate(lines, 1):
            if _amt(ln, "amount_ex_tax") and ln.get("tax_rate") is None:
                fail(
                    "line_rate_missing",
                    f"line {i} tax_rate is empty: copy the rate as printed",
                )
    if hsn_label:
        for i, ln in enumerate(lines, 1):
            if not str(ln.get("hsn_sac") or "").strip():
                fail(
                    "hsn_missing",
                    f"line {i} hsn_sac is empty: copy the HSN/SAC code as printed",
                )
    expected = _expected_tax(got, dedup, charges)
    if expected is not None:
        stated = (
            _amt(got, "tax_amount")
            if got.get("tax_amount") is not None
            else sum(
                _amt(got, k)
                for k in ("cgst_amount", "sgst_amount", "igst_amount")
            )
        )
        if abs(expected - stated) > max(1.00, 0.002 * expected):
            fail(
                "tax_rate_basis",
                "each line's tax_rate, and tax_amount: re-copy each as printed",
            )

    # R11: the place-of-supply state code, as `_components_consistent` reads it.
    place = str(got.get("place_of_supply") or "")
    code = "".join(ch for ch in place if ch.isdigit())[:2]
    if code:
        supplier = tax_ids.normalize(got.get("vendor_tax_id"))
        own = supplier[:2] if supplier[:2].isdigit() else ""
        cgst, sgst, igst = (
            got.get(k) for k in ("cgst_amount", "sgst_amount", "igst_amount")
        )
        wrong = not re.search(rf"(?<!\d){code}(?!\d)", text)
        if own and not (cgst is None and sgst is None and igst is None):
            cgst, sgst, igst = cgst or 0, sgst or 0, igst or 0
            if code == own:
                wrong |= bool(igst) or abs(cgst - sgst) > 0.02
            else:
                wrong |= bool(cgst or sgst)
        if wrong:
            fail(
                "place_of_supply_split",
                "place_of_supply, cgst_amount, sgst_amount and igst_amount: re-copy each as printed",
            )

    # R12: currency printed (raw text: `flat` drops the rupee sign).
    cur = str(got.get("currency") or "").strip().upper()
    if cur:
        if cur == "INR":
            seen = "₹" in text or re.search(r"\b(INR|Rs)\b", text, re.I)
        else:
            sign = _CURRENCY_SIGNS.get(cur)
            seen = (sign and sign in text) or re.search(
                rf"\b{re.escape(cur)}\b", upper
            )
        if not seen:
            fail(
                "currency_printed",
                f"currency {got.get('currency')!r}: copy the currency the invoice prints",
            )

    # R13: identifiers are whole tokens; PO and WA follow their label.
    labelled = {
        "po_number": PO_LABELS,
        "work_authorization_reference": WA_LABELS,
    }
    for k in ("invoice_number", "po_number", "work_authorization_reference"):
        v = got.get(k)
        if not v:
            continue
        if not _token_run(v, ft) or (
            k in labelled and not _after_label(v, labelled[k], text)
        ):
            fail(
                "identifier_token",
                f"{k} {v!r}: copy the whole identifier exactly as printed",
            )

    # R14: each party's name sits with its own GSTIN.
    vid = tax_ids.normalize(got.get("vendor_tax_id"))
    cid = tax_ids.normalize(got.get("customer_tax_id"))
    anchored = not (vid and vid == cid)
    for name_key, tid in (("vendor_name", vid), ("customer_name", cid)):
        if not tid or got.get(name_key) is None:
            continue
        ids = [m.start() for m in re.finditer(re.escape(tid), upper)]
        anchored &= any(
            abs(i - s) <= 300 or abs(i - e) <= 300
            for i in ids
            for s, e in spans.get(name_key, [])
        )
    if not anchored:
        fail(
            "party_anchor",
            "vendor_name, vendor_tax_id, customer_name and customer_tax_id: copy each party's name and GSTIN from its own block",
        )

    # R15: lines in printed order (2.2 compares only the first). Each line's
    # description must be printed after the line before it. A description
    # that is printed, but only earlier, is out of order; one not found in
    # one piece (a wrapped cell) is skipped.
    at = 0
    for ln in lines:
        want = _fold(str(ln.get("description") or ""))[0]
        if not want or folded[0].find(want) < 0:
            continue
        at = folded[0].find(want, at) + 1
        if not at:
            fail(
                "line_order", "line_items: list the lines in the order printed"
            )
            break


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
