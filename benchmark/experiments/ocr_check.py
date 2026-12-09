"""Can Gemini Decision 1 tell whether OCR read a scanned invoice correctly?

For each scanned benchmark invoice: OCR it the production way (Vision),
label the OCR good when every printed identifier and non-zero amount from
ground truth appears in the text, then ask Decision 1 -- given the PDF and
the OCR text -- whether the text matches. Scores Decision 1 against the
label.

    python -m benchmark.experiments.ocr_check --ids A,B --out benchmark/runs/x
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

from benchmark.experiments.hf_model import invoice_text
from benchmark.harness import dataset, normalize
from invoice_processing import decisions
from invoice_processing.extraction_gate import flat as _flat
from invoice_processing.extraction_gate import printed

IDENTS = (
    "invoice_number",
    "vendor_gstin",
    "customer_gstin",
    "po_number",
    "work_authorization_id",
)
AMOUNTS = ("stated_total", "cgst", "sgst", "igst")

QUESTIONS = {
    "identifiers_match": {
        "type": "noul",
        "instructions": (
            "Compare the OCR text with the document. Are the identifiers in "
            "the OCR text (invoice number, PO number, work authorization "
            "reference, GSTINs) exactly as printed in the document, character "
            "for character? Answer no if any letter or digit differs, for "
            "example 0 read as O or 1 read as I."
        ),
    },
    "amounts_match": {
        "type": "noul",
        "instructions": (
            "Are the amounts in the OCR text (line totals, CGST, SGST, IGST "
            "and the grand total) exactly as printed in the document? Answer "
            "no if any digit, comma or decimal point differs, for example "
            "29,128.00 read as 29.128.00."
        ),
    },
}


def ocr_misses(sub: dict, text: str) -> list[str]:
    """Printed values (from ground truth) the OCR text does not contain."""
    flat = _flat(text)
    out = [
        f"{k}={sub[k]}"
        for k in IDENTS
        if sub.get(k) and not printed(sub[k], flat, amount=False)
    ]
    amounts = [(k, sub.get(k)) for k in AMOUNTS] + [
        (f"line{i + 1}", ln.get("line_total"))
        for i, ln in enumerate(sub.get("lines") or [])
    ]
    out += [
        f"{k}={v}"
        for k, v in amounts
        if (normalize.amount(str(v or 0)) or 0) and not printed(v, flat, True)
    ]
    return out


def ask(pdf: Path, text: str) -> tuple[dict, int]:
    body = [
        {
            "type": "document",
            "mime_type": "application/pdf",
            "data": base64.b64encode(pdf.read_bytes()).decode(),
        },
        {"type": "text", "text": "OCR text:\n" + text},
    ]
    for attempt in range(8):  # the API rate-limits bursts with 429
        try:
            return decisions.ask(body, QUESTIONS, timeout=90)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429 or attempt == 7:
                raise
            time.sleep(min(60, 2**attempt + random.random()))  # noqa: S311
    raise RuntimeError("unreachable")


def run_one(rec: dict) -> dict:
    pdf = dataset.DATASET / rec["document_file"]
    text, vision_pages = invoice_text(pdf)
    misses = ocr_misses(rec["as_submitted"], text)
    answers, tokens = ask(pdf, text)
    p_ids = answers["identifiers_match"]["noul"]
    p_amt = answers["amounts_match"]["noul"]
    return {
        "invoice_id": rec["invoice_id"],
        "clean": not rec.get("faults"),
        "ocr_good": not misses,
        "ocr_misses": misses,
        "p_identifiers": p_ids,
        "p_amounts": p_amt,
        "decision_says_good": p_ids >= 0.5 and p_amt >= 0.5,
        "cost_usd": vision_pages * 0.0015 + decisions.cost_usd(tokens),
    }


def report(rows: list[dict]) -> str:
    def n(good, says):
        return sum(
            1
            for r in rows
            if r["ocr_good"] is good and r["decision_says_good"] is says
        )

    bad = [r for r in rows if not r["ocr_good"]]
    lines = [
        f"# Decision 1 as an OCR cross-check, {len(rows)} scans",
        "",
        "| | Decision 1: OCR good | Decision 1: OCR bad |",
        "|---|---|---|",
        f"| OCR really good | {n(True, True)} | {n(True, False)} |",
        f"| OCR really bad | **{n(False, True)}** (missed) | {n(False, False)} |",
        "",
        f"Cost per scan (Vision + Decision 1): "
        f"${sum(r['cost_usd'] for r in rows) / max(len(rows), 1):.5f}",
        "",
        "## Scans where OCR misread a value",
        "",
        "| Invoice | p(ids ok) | p(amounts ok) | Misread |",
        "|---|---|---|---|",
    ]
    lines += [
        f"| {r['invoice_id']} | {r['p_identifiers']:.2f} | "
        f"{r['p_amounts']:.2f} | {', '.join(r['ocr_misses'])[:120]} |"
        for r in bad
    ]
    good = sorted(
        min(r["p_identifiers"], r["p_amounts"]) for r in rows if r["ocr_good"]
    )
    lines += ["", f"Lowest score on good OCR: {good[:5]}"]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", required=True)
    ap.add_argument("--out", default="benchmark/runs/ocr-check")
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args(argv)
    gt = dataset.ground_truth()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log = out / "results.jsonl"
    done = {}
    if log.exists():
        for line in log.read_text().splitlines():
            r = json.loads(line)
            if "error" not in r:
                done[r["invoice_id"]] = r
    todo = [i for i in args.ids.split(",") if i not in done]
    with ThreadPoolExecutor(args.workers) as ex, log.open("a") as f:
        futs = {ex.submit(run_one, gt[i]): i for i in todo}
        for fut in as_completed(futs):
            try:
                r = fut.result()
            except Exception as e:  # recorded; a rerun resumes
                r = {
                    "invoice_id": futs[fut],
                    "error": f"{type(e).__name__}: {e}",
                }
            f.write(json.dumps(r) + "\n")
            f.flush()
            if "error" not in r:
                done[r["invoice_id"]] = r
            print(r["invoice_id"], r.get("decision_says_good", r.get("error")))
    (out / "report.md").write_text(report(list(done.values())))
    print((out / "report.md").read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
