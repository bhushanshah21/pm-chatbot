"""Read every sample PDF back with pdfplumber and check it against manifest.json."""
import json, re, sys
from decimal import Decimal as D
from pathlib import Path
import pdfplumber

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/mnt/project-files/pm-advisor/sample-pdfs")
man = json.loads((ROOT / "manifest.json").read_text())


def money(x, cents=True):
    x = D(str(x))
    s = f"{abs(x):,.2f}" if cents else f"{abs(x):,.0f}"
    return f"(${s})" if x < 0 else f"${s}"


def parse_money(s):
    s = (s or "").strip()
    neg = s.startswith("(")
    v = D(re.sub(r"[^\d.]", "", s) or "0")
    return -v if neg else v


def read(path):
    with pdfplumber.open(path) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
        tables = [t for p in pdf.pages for t in p.extract_tables()]
        return text, tables, len(pdf.pages)


def rows_with_header(tables, first_cell):
    out = []
    for t in tables:
        if t and t[0] and (t[0][0] or "").strip() == first_cell:
            out += t[1:]
    return out


fails, checked, pages = [], 0, 0
for p in man["projects"]:
    text, tables, n = read(ROOT / p["file"]); pages += n; checked += 1
    for s in [p["project_number"], p["name"], p["pm_name"], p["owner"], money(p["budget"], False), "SAMPLE DATA"]:
        if s not in text: fails.append((p["file"], f"missing text {s!r}"))
    reg = rows_with_header(tables, "Contract no.")
    got = {r[0]: parse_money(r[3]) for r in reg if r[0]}
    want = {c["contract_number"]: D(str(c["contract_value"])) for c in p["contracts"]}
    if got != want: fails.append((p["file"], f"register mismatch {got} vs {want}"))
    bud = rows_with_header(tables, "Cost code")
    if sum(parse_money(r[2]) for r in bud if r[1] != "TOTAL") != D(str(p["budget"])): fails.append((p["file"], "budget lines do not sum"))
    for c in p["contracts"]:
        text, tables, n = read(ROOT / c["file"]); pages += n; checked += 1
        for s in [c["contract_number"], p["project_number"], c["vendor"]["name"], money(c["contract_value"])]:
            if s not in text: fails.append((c["file"], f"missing text {s!r}"))
        key = "Item" if c["layout"] == "A" else "Line"
        rows = [r for r in rows_with_header(tables, key) if r[0]]
        amt_col = 2 if c["layout"] == "A" else 5
        if len(rows) != len(c["schedule_of_values"]): fails.append((c["file"], f"SOV rows {len(rows)} != {len(c['schedule_of_values'])}"))
        for r, w in zip(rows, c["schedule_of_values"]):
            if parse_money(r[amt_col]) != D(str(w["amount"])) or r[1].replace("\n", " ") != w["description"]:
                fails.append((c["file"], f"SOV row mismatch {r} vs {w['description']} {w['amount']}"))
        for co in c["change_orders"]:
            text, tables, n = read(ROOT / co["file"]); pages += n; checked += 1
            for s in [co["co_number"], co["contract_number"], co["project_number"], co["status"].upper(), money(co["amount"]), money(co["revised_contract_value"])]:
                if s not in text: fails.append((co["file"], f"missing text {s!r}"))
            rows = [r for r in rows_with_header(tables, "No.") if r[0]]
            if len(rows) != len(co["line_items"]) or any(parse_money(r[5]) != D(str(li["amount"])) for r, li in zip(rows, co["line_items"])):
                fails.append((co["file"], f"line items mismatch {rows}"))

print(f"Checked {checked} PDFs ({pages} pages).")
for f in fails: print("FAIL", *f)
print("ALL OK" if not fails else f"{len(fails)} problems")
