"""Write stand-in model responses for the 39 sample PDFs, for offline tests.

    python testdata/tools/make_extraction_fixtures.py [OUTPUT_DIR]

These are NOT recorded Claude output. They are what a model that read every
document perfectly would return, in the exact shape of the extraction schema:
each value as printed on the page, found by looking for the manifest's value
on the page next to its label, with that page number and a quote copied from
the page. They let CI run stages 6 to 8 (normalising, checks, publishing,
point-in-time figures) with no API key and no cost, and prove the pipeline
turns a correct reading into correct rows. They say nothing about how well
the model reads; the live extraction eval (CI job `extraction-live`, which
runs when the ANTHROPIC_API_KEY secret is set) measures that.

The script fails if a manifest value can't be found on its page, so the
fixtures can't drift from the PDFs.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pm_advisor.extract.schemas import FIELDS, TEXT  # noqa: E402
from pm_advisor.ingest.normalize import (  # noqa: E402
    parse_date, parse_int, parse_money, parse_percent, squash,
)
from pm_advisor.ingest.textlayer import read_pdf  # noqa: E402

SAMPLE = ROOT / "testdata" / "sample-pdfs"
OUT = ROOT / "testdata" / "extraction-fixtures"

TOKENS = {
    "money": re.compile(r"\(?\$[\d,]+(?:\.\d\d)?\)?"),
    "date": re.compile(r"[A-Z][a-z]+ \d{1,2}, \d{4}|\d{2}/\d{2}/\d{4}"),
    "percent": re.compile(r"\d+(?:\.\d+)?%"),
    "int": re.compile(r"[+-]?\d+(?: calendar)? (?:days|months)"),
    "id": re.compile(r"[A-Z]{1,4}-\d{3,4}(?:-\d{2,3})?"),
    "status": re.compile(r"APPROVED|PENDING|REJECTED"),
}
PARSE = {"money": parse_money, "date": parse_date, "percent": parse_percent, "int": parse_int,
         "id": lambda s: s, "status": lambda s: s.capitalize()}

# Label words that sit next to each figure, lower case.
HINTS = {
    "contract_number": ["subcontract no", "sc-"], "project_number": ["project", "prj-"],
    "vendor_id": ["vendor id"], "contract_value": ["sum of", "order value"],
    "executed": ["agreement date", "work order"], "start_date": ["commence", "start", "work period"],
    "completion": ["no later than", "complete by", "work period"],
    "retainage_pct": ["retainage"], "ld_per_day": ["damages", "per day"],
    "notice_days": ["notice", "claims for added"], "warranty_months": ["warrant"],
    "schedule_total": ["total"],
    "co_number": ["change order no"], "issued": ["date issued"], "amount": ["total this change order"],
    "schedule_days": ["this change order"], "status": ["status:"], "status_date": ["status:"],
    "original_contract_value": ["original subcontract sum"],
    "prior_approved_changes": ["previously approved"],
    "contract_value_prior": ["prior to this change order"],
    "revised_contract_value": ["new subcontract sum"], "original_completion": ["original completion"],
    "prior_approved_days": ["prior approved extensions"], "revised_completion": ["revised completion"],
    "pm_id": ["project manager"], "budget": ["approved budget"], "start_date_p": ["start date"],
    "substantial_completion": ["substantial completion"], "budget_total": ["total"],
}


def spans(page_text: str) -> list[str]:
    """Each line, and each pair of consecutive lines (a label above its value)."""
    lines = [ln for ln in page_text.splitlines() if ln.strip()]
    return lines + [a + "\n" + b for a, b in zip(lines, lines[1:])]


def find_figure(doc, name: str, kind: str, want, hints: list[str]) -> dict:
    best = None
    for page in doc.pages:
        for span in spans(page.text):
            low = squash(span).lower()
            if not any(h in low for h in hints):
                continue
            for tok in TOKENS[kind].findall(span):
                if PARSE[kind](tok) == want:
                    cand = (len(span), page.number, tok, span)
                    best = min(best, cand) if best else cand
    if best is None:
        raise SystemExit(f"{doc.path.name}: can't find {name} = {want!r}")
    _, page, tok, span = best
    return {"value": tok, "page": page, "quote": squash(span)}


def find_text(doc, name: str, want: str | None) -> dict:
    if not want:
        return {"value": "", "page": 0, "quote": ""}
    words = re.findall(r"[a-z0-9]+", want.lower())
    for page in doc.pages:
        have = set(re.findall(r"[a-z0-9]+", page.text.lower()))
        if all(w in have for w in words):
            quote = want if squash(want) in squash(page.text) else ""
            return {"value": want, "page": page.number, "quote": quote}
    raise SystemExit(f"{doc.path.name}: can't find text {name} = {want!r}")


def figure_or_blank(doc, name, kind, want, hints):
    if want is None or want == "":
        return {"value": "", "page": 0, "quote": ""}
    return find_figure(doc, name, kind, want, hints)


def money(x) -> Decimal | None:
    return None if x is None else Decimal(str(x)).quantize(Decimal("0.01"))


def iso(x) -> date | None:
    return None if not x else date.fromisoformat(x)


def table_lines(doc, first_header: str) -> list[dict]:
    for t in doc.tables:
        if t.header and t.header[0].lower() == first_header:
            heads = [h.lower() for h in t.header]

            def col(*names):
                return next((i for i, h in enumerate(heads) if h in names), None)
            q, u, p = col("qty"), col("unit"), col("unit price", "unit cost")
            a = col("scheduled value", "extended", "amount")
            out = []
            for row in t.rows:
                c = row.cells
                if not c[0].strip():
                    continue
                out.append({"item": c[0], "description": c[1],
                            "quantity": c[q] if q is not None else "", "unit": c[u] if u is not None else "",
                            "unit_price": c[p] if p is not None else "", "amount": c[a], "page": row.page})
            return out
    raise SystemExit(f"{doc.path.name}: no table starting with {first_header!r}")


def contract_output(doc, c) -> dict:
    v = c["vendor"]
    layout_b = c["layout"] == "B"
    vendor_id_printed = v["vendor_id"] if any(v["vendor_id"] in p.text for p in doc.pages) else None
    out = {
        "contract_number": find_figure(doc, "contract_number", "id", c["contract_number"],
                                       HINTS["contract_number"]),
        "project_number": find_figure(doc, "project_number", "id", c["project_number"], HINTS["project_number"]),
        "vendor_name": find_text(doc, "vendor_name", v["name"]),
        "vendor_id": figure_or_blank(doc, "vendor_id", "id", vendor_id_printed, HINTS["vendor_id"]),
        "vendor_license": find_text(doc, "vendor_license", None if layout_b else v.get("license")),
        "vendor_address": find_text(doc, "vendor_address", v.get("address")),
        "vendor_contact": find_text(doc, "vendor_contact", v.get("contact")),
        "vendor_phone": find_text(doc, "vendor_phone", None if layout_b else v.get("phone")),
        "vendor_email": find_text(doc, "vendor_email", v.get("email")),
        "scope": find_text(doc, "scope", c["scope"]),
        "payment_terms": find_text(doc, "payment_terms", c["payment_terms"]),
    }
    for name, kind, want in [
        ("contract_value", "money", money(c["contract_value"])), ("executed", "date", iso(c["executed"])),
        ("start_date", "date", iso(c["start"])), ("completion", "date", iso(c["completion"])),
        ("retainage_pct", "percent", money(c["retainage_pct"])), ("ld_per_day", "money", money(c["ld_per_day"])),
        ("notice_days", "int", c["notice_days"]), ("warranty_months", "int", c["warranty_months"]),
        ("schedule_total", "money", money(c["contract_value"]))]:
        out[name] = find_figure(doc, name, kind, want, HINTS[name])
    out["lines"] = table_lines(doc, "line" if layout_b else "item")
    assert [money(parse_money(ln["amount"])) for ln in out["lines"]] == [
        money(s["amount"]) for s in c["schedule_of_values"]], doc.path
    out["notes"] = ""
    return out


def change_order_output(doc, co) -> dict:
    out = {
        "vendor_name": find_text(doc, "vendor_name", co["vendor_name"]),
        "reason_category": find_text(doc, "reason_category", co["reason_category"]),
        "title": find_text(doc, "title", co["title"]),
        "description": find_text(doc, "description", co["description"]),
        "decided_by": find_text(doc, "decided_by", co["decided_by"]),
        "rejection_reason": find_text(doc, "rejection_reason", co["rejection_reason"]),
    }
    for name, kind, want in [
        ("co_number", "id", co["co_number"]), ("project_number", "id", co["project_number"]),
        ("contract_number", "id", co["contract_number"]), ("issued", "date", iso(co["issued"])),
        ("amount", "money", money(co["amount"])), ("schedule_days", "int", co["schedule_days"]),
        ("status", "status", co["status"]), ("status_date", "date", iso(co["status_date"])),
        ("original_contract_value", "money", money(co["original_contract_value"])),
        ("prior_approved_changes", "money", money(co["prior_approved_changes"])),
        ("contract_value_prior", "money", money(co["contract_value_prior"])),
        ("revised_contract_value", "money", money(co["revised_contract_value"])),
        ("original_completion", "date", iso(co["original_completion"])),
        ("prior_approved_days", "int", co["prior_approved_days"]),
        ("revised_completion", "date", iso(co["revised_completion"]))]:
        hints = HINTS.get(name, [name.replace("_", " ")])
        if name == "project_number":
            hints = ["project no"]
        if name == "contract_number":
            hints = ["subcontract no"]
        out[name] = figure_or_blank(doc, name, kind, want, hints)
    out["lines"] = table_lines(doc, "no.")
    assert [money(parse_money(ln["amount"])) for ln in out["lines"]] == [
        money(li["amount"]) for li in co["line_items"]], doc.path
    out["notes"] = ""
    return out


def project_output(doc, p) -> dict:
    out = {name: find_text(doc, name, p.get(key)) for name, key in [
        ("name", "name"), ("location", "location"), ("owner", "owner"), ("owner_rep", "owner_rep"),
        ("pm_name", "pm_name"), ("superintendent", "superintendent"),
        ("delivery_method", "delivery_method"), ("building_type", "building_type"),
        ("description", "description")]}
    out["project_number"] = find_figure(doc, "project_number", "id", p["project_number"], ["project number"])
    out["pm_id"] = find_figure(doc, "pm_id", "id", p["pm_id"], HINTS["pm_id"])
    out["budget"] = find_figure(doc, "budget", "money", money(p["budget"]), HINTS["budget"])
    out["budget_total"] = find_figure(doc, "budget_total", "money", money(p["budget"]), HINTS["budget_total"])
    out["start_date"] = find_figure(doc, "start_date", "date", iso(p["start_date"]), HINTS["start_date_p"])
    out["substantial_completion"] = find_figure(doc, "substantial_completion", "date",
                                                iso(p["substantial_completion"]),
                                                HINTS["substantial_completion"])
    out["milestones"] = []
    for m in p["milestones"]:
        printed = iso(m["date"]).strftime("%m/%d/%Y")
        page = next(pg.number for pg in doc.pages if printed in pg.text and m["name"] in pg.text)
        out["milestones"].append({"name": m["name"], "date": printed, "page": page})
    out["budget_lines"] = []
    for t in doc.tables:
        if t.header and t.header[0].lower() == "cost code":
            for row in t.rows:
                c = row.cells
                if c[0].strip():
                    out["budget_lines"].append({"cost_code": c[0], "description": c[1], "budget": c[2],
                                                "committed": c[3], "page": row.page})
    assert len(out["budget_lines"]) == len(p["budget_lines"]), doc.path
    out["notes"] = ""
    return out


def write(doc, doc_type: str, output: dict, out_dir: Path = OUT) -> None:
    missing = [f.name for f in FIELDS[doc_type] if f.name not in output]
    assert not missing, (doc.path, missing)
    for f in FIELDS[doc_type]:     # text fields keep the page's own spelling
        if f.kind == TEXT and output[f.name]["value"] and not output[f.name]["quote"]:
            output[f.name]["quote"] = output[f.name]["value"]
    rec = {"sha256": doc.sha256, "doc_type": doc_type, "source": "synthetic-from-manifest",
           "model": "synthetic",
           "file": doc.path.relative_to(SAMPLE).as_posix(), "output": output}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / (doc.path.stem + ".json")).write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out_dir = Path(argv[0]) if argv else OUT
    manifest = json.loads((SAMPLE / "manifest.json").read_text())
    n = 0
    for p in manifest["projects"]:
        doc = read_pdf(SAMPLE / p["file"])
        write(doc, "project_summary", project_output(doc, p), out_dir)
        n += 1
        for c in p["contracts"]:
            doc = read_pdf(SAMPLE / c["file"])
            write(doc, "work_order" if c["layout"] == "B" else "subcontract", contract_output(doc, c), out_dir)
            n += 1
            for co in c["change_orders"]:
                doc = read_pdf(SAMPLE / co["file"])
                write(doc, "change_order", change_order_output(doc, co), out_dir)
                n += 1
    print(f"wrote {n} fixtures to {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
