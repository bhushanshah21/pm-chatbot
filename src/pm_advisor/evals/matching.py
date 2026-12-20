"""Score stages 2 to 4 against manifest.json.

  * matching: did each file land on the right project, contract and change
    order, automatically? A file in review counts as not matched. A file
    matched automatically to the wrong project is a leak risk and fails the
    gate on its own.
  * classification: document type and contract layout.
  * tables: does the text layer give back every schedule of values line and
    change order line item, with the right amounts? Step 3 builds field
    extraction on these tables, so their row counts are checked now.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable

from pm_advisor.evals.scoring import GATES
from pm_advisor.ingest.normalize import parse_money

LAYOUT_TYPE = {"A": "subcontract", "B": "work_order"}


@dataclass(frozen=True)
class Expected:
    rel_path: str
    doc_type: str
    layout_variant: str | None
    project_id: str
    contract_id: str | None
    co_id: str | None
    lines: tuple[Decimal, ...] = ()        # SOV, pricing schedule or CO line amounts, in order
    total: Decimal | None = None


def expected_from_manifest(manifest: dict) -> dict[str, Expected]:
    out: dict[str, Expected] = {}
    for p in manifest["projects"]:
        pid = p["project_number"]
        out[p["file"]] = Expected(p["file"], "project_summary", None, pid, None, None)
        for c in p["contracts"]:
            cid = c["contract_number"]
            out[c["file"]] = Expected(
                c["file"], LAYOUT_TYPE[c["layout"]], c["layout"], pid, cid, None,
                tuple(Decimal(str(s["amount"])) for s in c["schedule_of_values"]),
                Decimal(str(c["contract_value"])))
            for co in c["change_orders"]:
                out[co["file"]] = Expected(
                    co["file"], "change_order", None, pid, cid, co["co_number"],
                    tuple(Decimal(str(li["amount"])) for li in co["line_items"]),
                    Decimal(str(co["amount"])))
    return out


@dataclass
class MatchingScore:
    total: int = 0
    classified: int = 0
    matched: int = 0               # right project, contract and CO, automatically
    in_review: int = 0
    wrong_auto: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)

    @property
    def project_match(self) -> float:
        return self.matched / self.total if self.total else 0.0

    @property
    def classification(self) -> float:
        return self.classified / self.total if self.total else 0.0

    @property
    def passed(self) -> bool:
        return (self.project_match >= GATES["project_match"] and not self.wrong_auto
                and not self.unexpected and self.classification == 1.0)


def score_matching(results: Iterable, expected: dict[str, Expected]) -> MatchingScore:
    """results: pipeline.DocumentResult objects (or anything with the same attributes)."""
    score = MatchingScore(total=len(expected))
    seen = set()
    for r in results:
        exp = expected.get(r.rel_path)
        if exp is None:
            score.unexpected.append(r.rel_path)
            continue
        seen.add(r.rel_path)
        layout = r.classification.layout_variant if r.classification else None
        if r.doc_type == exp.doc_type and layout == exp.layout_variant:
            score.classified += 1
        else:
            score.errors.append((r.rel_path, f"type {r.doc_type}/{layout}, expected {exp.doc_type}/{exp.layout_variant}"))
        if r.status == "in_review":
            score.in_review += 1
            score.errors.append((r.rel_path, "in review: " + "; ".join(r.reasons)))
            continue
        got = (r.project_id, r.contract_id, r.co_id)
        want = (exp.project_id, exp.contract_id, exp.co_id)
        if r.project_id is not None and r.project_id != exp.project_id:
            score.wrong_auto.append(r.rel_path)
        if r.status == "matched" and got == want:
            score.matched += 1
        else:
            score.errors.append((r.rel_path, f"{r.status} {got}, expected {want}"))
    for missing in sorted(set(expected) - seen):
        score.errors.append((missing, "not processed"))
    return score


@dataclass
class TableScore:
    tables: int = 0
    tables_ok: int = 0             # right number of lines
    cells: int = 0
    cells_ok: int = 0              # amounts equal to the cent
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def row_count(self) -> float:
        return self.tables_ok / self.tables if self.tables else 0.0

    @property
    def cell_match(self) -> float:
        return self.cells_ok / self.cells if self.cells else 0.0

    @property
    def passed(self) -> bool:
        return self.row_count >= GATES["table_row_count"] and self.cell_match >= GATES["table_cell_match"]


# First header cell of the line table in each document type.
LINE_TABLE_HEADERS = {"subcontract": "item", "work_order": "line", "change_order": "no."}
AMOUNT_HEADERS = ("scheduled value", "extended", "amount")


def line_table(parsed, doc_type: str):
    """The schedule of values, pricing schedule or CO cost breakdown, as
    (amounts of the numbered lines, printed total)."""
    key = LINE_TABLE_HEADERS.get(doc_type)
    for t in parsed.tables:
        if not t.header or t.header[0].lower() != key:
            continue
        col = next((i for i, h in enumerate(t.header) if h.lower() in AMOUNT_HEADERS), None)
        if col is None:
            continue
        lines, total = [], None
        for row in t.rows:
            cells = row.cells
            if cells[0].strip():
                lines.append(parse_money(cells[col]))
            elif any("total" in c.lower() for c in cells):
                total = parse_money(cells[col])
        return lines, total
    return None, None


def score_tables(results: Iterable, expected: dict[str, Expected]) -> TableScore:
    score = TableScore()
    for r in results:
        exp = expected.get(r.rel_path)
        if exp is None or not exp.lines or r.parsed is None:
            continue
        score.tables += 1
        lines, total = line_table(r.parsed, exp.doc_type)
        if lines is None:
            score.errors.append((r.rel_path, "line table not found"))
            score.cells += len(exp.lines)
            continue
        if len(lines) == len(exp.lines):
            score.tables_ok += 1
        else:
            score.errors.append((r.rel_path, f"{len(lines)} lines, expected {len(exp.lines)}"))
        for i, want in enumerate(exp.lines):
            score.cells += 1
            got = lines[i] if i < len(lines) else None
            if got == want:
                score.cells_ok += 1
            else:
                score.errors.append((r.rel_path, f"line {i + 1}: {got}, expected {want}"))
        score.cells += 1
        if total == exp.total:
            score.cells_ok += 1
        else:
            score.errors.append((r.rel_path, f"total {total}, expected {exp.total}"))
    return score
