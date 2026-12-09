"""Inkling on the benchmark: the production extractor and gate, scored on every field.

Runs `invoice_processing.inkling.extract` and `extraction_gate.check` exactly as
production does (one gate-worded retry), then scores the result against the
printed values. Unsafe = the gate passed but a scored field is wrong.

    set -a; source .env; set +a   # HF_TOKEN; Vision needs ADC + PROJECT_ID
    uv run python -m benchmark.experiments.hf_model --n 10

An experiment, not product code: nothing in the pipeline imports it.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from pathlib import Path

from benchmark.harness import dataset, normalize
from benchmark.harness.score import HEADER_FIELDS, TOTAL_FIELDS, _match
from invoice_processing import extraction_gate, inkling
from invoice_processing.shared_libraries.acting import (
    general_invoice_agent as gia,
)

FIELDS = [app for app, _, _ in HEADER_FIELDS + TOTAL_FIELDS]
LINE_FIELDS = (  # as score.extraction_metrics
    ("description", "description", "fold"),
    ("quantity", "quantity", "amount"),
    ("unit_price", "unit_price", "amount"),
    ("amount_ex_tax", "line_total", "amount"),
    ("hsn_sac", "hsn_sac", "ident"),
)


def invoice_text(pdf: Path) -> tuple[str, int]:
    """The production order: the PDF's own text, else Vision OCR.

    Returns the text and how many pages went to Vision (for cost)."""
    text = gia.extract_pdf_to_markdown(pdf)
    if gia._has_text(text):
        return text, 0
    text = gia.extract_pdf_with_vision(pdf)
    return text, text.count("## Page ")


def _bad(kind: str, got, want) -> bool:
    """Wrong, or unreadable (match is None) where something is printed."""
    if kind == "amount" and got in (None, ""):
        # the pipeline reads a null amount as 0 (`cgst or 0`): a null is right
        # where 0 is expected, and stays wrong where something is printed
        return (normalize.amount(str(want)) or 0) != 0
    m = _match(kind, got, want)
    return m is False or (m is None and want not in (None, ""))


# The generator drops the HSN/SAC column for these variants
# (gen_render.render_invoice_pdf: show_hsn = show_gstin and show_tax), but the
# record keeps each line's code. Nothing is printed, so null is right.
NO_HSN_COLUMN = {
    "NO_TAX_BREAKUP",
    "BILL_OF_SUPPLY",
    "TITLE_INVOICE_NO_TAX_FIELDS",
    "MISSING_GSTIN",
}


def score(got: dict, rec: dict) -> list[dict]:
    """Every scored field that is wrong, with what was read and what is printed."""
    sub = dict(rec["as_submitted"])
    if sub.get("tax_compliance_variant") in NO_HSN_COLUMN:
        sub["lines"] = [ln | {"hsn_sac": None} for ln in sub.get("lines") or []]
    sub["_total_before_tax"] = str(
        (normalize.amount(sub.get("taxable_amount")) or 0)
        + (normalize.amount(sub.get("other_charges_total")) or 0)
    )
    wrong = []
    for app, gt, kind in HEADER_FIELDS + TOTAL_FIELDS:
        v = got.get(app)
        v = None if v is None else str(v)
        if _bad(kind, v, sub.get(gt)):
            wrong.append({"field": app, "got": v, "expected": sub.get(gt)})
    gl, wl = got.get("line_items") or [], sub.get("lines") or []
    if len(gl) != len(wl):  # as score.extraction_metrics: count, then zip
        wrong.append(
            {"field": "line_count", "got": len(gl), "expected": len(wl)}
        )
    for i, (g, w) in enumerate(zip(gl, wl, strict=False), 1):
        for app, gt, kind in LINE_FIELDS:
            if _bad(kind, g.get(app), w.get(gt)):
                wrong.append(
                    {
                        "field": f"line{i}.{app}",
                        "got": g.get(app),
                        "expected": w.get(gt),
                    }
                )
    return wrong


def _read(pdf: Path, text: str, read_by: str, note: str = ""):
    """One extraction and its gate verdict; an unusable reply is a gate failure."""
    try:
        got, usage = inkling.extract(pdf, text, note)
    except inkling.InklingReplyError as e:
        fail = [extraction_gate.GateFailure("reply", str(e)[:200], False)]
        return None, {}, fail
    return got, usage, extraction_gate.check(got, text, read_by)


def run_one(rec: dict) -> dict:
    out = {"invoice_id": rec["invoice_id"], "pages": rec["page_count"]}
    t0 = time.time()
    pdf = dataset.DATASET / rec["document_file"]
    cost = 0.0
    try:
        text, vision_pages = invoice_text(pdf)
        read_by = "vision" if vision_pages else "pdfplumber"
        got, usage, fails = _read(pdf, text, read_by)
        cost += usage.get("cost_usd") or 0
        retried = bool(fails) and not any(
            f.code in extraction_gate.STOP_CODES for f in fails
        )
        if retried:
            got, usage, fails = _read(
                pdf, text, read_by, extraction_gate.retry_note(fails)
            )
            cost += usage.get("cost_usd") or 0
    except Exception as e:  # LlmUnavailable, network: the rerun retries these
        return out | {
            "error": f"{type(e).__name__}: {e}"[:300],
            "seconds": round(time.time() - t0, 1),
        }
    wrong = score(got, rec) if got else []
    return out | {
        "gate_pass": not fails,
        "codes": sorted({f.code for f in fails}),
        "retried": retried,
        "wrong": wrong,
        "unsafe": not fails and bool(wrong),
        "faults": len(rec.get("faults") or []),
        "got": got,
        "source": read_by,
        "hf_cost_usd": round(cost, 6),
        "vision_usd": round(vision_pages * gia.VISION_USD_PER_PAGE, 6),
        "seconds": round(time.time() - t0, 1),
    }


def report(model: str, results: list[dict]) -> str:
    n = len(results)
    ok = [r for r in results if "error" not in r]
    unsafe = [r for r in ok if r["unsafe"]]
    codes = Counter(c for r in ok for c in r["codes"])
    cost = sum(r["hf_cost_usd"] for r in ok) / max(len(ok), 1)
    L = [
        f"# {model} on {n} invoices\n",
        "| | |",
        "|---|---|",
        f"| Ran without error | {len(ok)} / {n} |",
        f"| Gate passed | {sum(r['gate_pass'] for r in ok)} / {len(ok)} |",
        f"| Retried | {sum(r['retried'] for r in ok)} |",
        f"| **Unsafe (gate passed, a field wrong)** | **{len(unsafe)}** |",
        f"| Gate passed, all fields correct | {sum(r['gate_pass'] and not r['wrong'] for r in ok)} |",
        f"| Gate failed (would go to review) | {sum(not r['gate_pass'] for r in ok)} |",
        f"| Mean HF cost per invoice | ${cost:.5f} |",
        "",
        "## Gate failure codes\n",
    ]
    L += [f"- {c}: {k}" for c, k in codes.most_common()] or ["- none"]
    L += ["", "## Unsafe invoices\n"]
    for r in unsafe:
        L.append(f"- {r['invoice_id']} (faults {r['faults']}):")
        L += [
            f"  - {w['field']}: "
            + (
                f"missing (got {w['got']!r}), expected {w['expected']!r}"
                if w["got"] in (None, "")
                else f"got {w['got']!r}, expected {w['expected']!r}"
            )
            for w in r["wrong"]
        ]
    if not unsafe:
        L.append("- none")
    errs = [r for r in results if "error" in r]
    if errs:
        L += ["", "## Errors\n"] + [
            f"- {r['invoice_id']}: {r['error']}" for r in errs
        ]
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument(
        "--ids", help="comma-separated invoice ids instead of a sample"
    )
    ap.add_argument("--out", default="benchmark/runs/hf-model")
    ap.add_argument(
        "--rescore",
        action="store_true",
        help="re-score stored results.jsonl, no model calls",
    )
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument(
        "--scale", type=float, default=inkling.SCALE, help="render scale"
    )
    args = ap.parse_args(argv)
    inkling.page_images = partial(inkling.page_images, scale=args.scale)
    gt = dataset.ground_truth()
    pool = sorted(k for k, r in gt.items() if r["record_kind"] != "NONDOC")
    ids = (
        args.ids.split(",")
        if args.ids
        else sorted(random.Random(args.seed).sample(pool, args.n))  # noqa: S311
    )
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log = out / "results.jsonl"  # one line per finished invoice; rerun resumes
    done = {}
    if log.exists():
        for line in log.read_text().splitlines():
            r = json.loads(line)
            if "error" not in r:
                done[r["invoice_id"]] = r
    if args.rescore:  # same stored reads, current gate and scoring rules
        # ponytail: re-gates the stored final read only (no retry offline).
        # Vision text is not free; anchored here, not to the working directory.
        cache = Path(__file__).resolve().parents[1] / "runs" / "texts.json"
        texts = json.loads(cache.read_text()) if cache.exists() else {}
        for i, r in done.items():
            rec = gt[i]
            if r["got"]:
                if i not in texts:
                    texts[i] = invoice_text(
                        dataset.DATASET / rec["document_file"]
                    )[0]
                fails = extraction_gate.check(r["got"], texts[i], r["source"])
                r["gate_pass"] = not fails
                r["codes"] = sorted({f.code for f in fails})
            r["wrong"] = score(r["got"], rec) if r["got"] else []
            r["unsafe"] = r["gate_pass"] and bool(r["wrong"])
        cache.write_text(json.dumps(texts))
    todo = [] if args.rescore else [i for i in ids if i not in done]
    ex = ThreadPoolExecutor(args.workers)
    futs = {ex.submit(run_one, gt[i]): i for i in todo}
    with log.open("a") as f:
        for n, fut in enumerate(as_completed(futs), 1):
            r = fut.result()
            done[r["invoice_id"]] = r
            f.write(json.dumps(r, default=str) + "\n")
            f.flush()
            print(
                f"{n}/{len(todo)} {r['invoice_id']} {r.get('error') or [w['field'] for w in r['wrong']]}",
                flush=True,
            )
    ex.shutdown(wait=False)
    results = [done[i] for i in ids]
    (out / "results.json").write_text(
        json.dumps(results, indent=1, default=str)
    )
    md = report(inkling.MODEL, results)
    (out / "report.md").write_text(md)
    print(md, flush=True)
    os._exit(0)  # don't wait on a thread abandoned by _post_with_deadline


if __name__ == "__main__":
    main()
