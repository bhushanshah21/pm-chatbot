"""A reviewer's corrections, applied over the model's answer. No database.

A correction has a path:
  * a field: its name, e.g. "contract_value". The value is the field as the
    model gives it, {"value": printed text, "page": n, "quote": span}.
  * a table cell: "<table>/<row>/<column>", row counted from 1, e.g.
    "lines/4/amount". The value is the cell text as printed.

The corrected answer has exactly the model's shape, so the step 3 code
(build, checks, rows) runs on it unchanged, and it can be saved as a recorded
answer for the evals.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from decimal import Decimal

from pm_advisor.extract.schemas import FIELDS, FIGURE_KINDS, MONEY, TABLES
from pm_advisor.ingest.normalize import parse_amount_or_zero, parse_money, squash

MONEY_CELLS = {"amount", "unit_price", "budget", "committed"}
CELL_PATH = re.compile(r"^(?P<table>[a-z_]+)/(?P<row>[1-9][0-9]{0,3})/(?P<col>[a-z_]+)$")


class CorrectionError(ValueError):
    """A correction that can't apply to this document type."""


@dataclass
class Correction:
    path: str
    value: object               # dict for a field, str for a table cell
    model_value: object = None  # what the model answered
    corrected_by: str = ""
    corrected_at: object = None


def field_names(doc_type: str) -> list[str]:
    return [f.name for f in FIELDS[doc_type]]


def table_columns(doc_type: str, table: str) -> list[str]:
    _, item = TABLES[doc_type][table]
    return [c for c in item["properties"] if c != "page"]


def check_path(doc_type: str, path: str) -> tuple[str, int | None, str | None]:
    """(field or table, row, column) for a valid path; raises otherwise."""
    if path in field_names(doc_type):
        return path, None, None
    m = CELL_PATH.match(path)
    if m and m["table"] in TABLES[doc_type] and m["col"] in table_columns(doc_type, m["table"]):
        return m["table"], int(m["row"]), m["col"]
    raise CorrectionError(f"{path} is not a field or table cell of a {doc_type}")


def get(output: dict, doc_type: str, path: str):
    name, row, col = check_path(doc_type, path)
    if row is None:
        f = output.get(name) or {}
        return {"value": str(f.get("value") or ""), "page": int(f.get("page") or 0),
                "quote": str(f.get("quote") or "")}
    rows = output.get(name) or []
    if row > len(rows):
        raise CorrectionError(f"{path}: the table has {len(rows)} rows")
    return str(rows[row - 1].get(col) or "")


def apply(output: dict, doc_type: str, corrections: dict[str, Correction]) -> dict:
    """The model's answer with every correction applied (a new dict)."""
    out = copy.deepcopy(output)
    for path, c in corrections.items():
        name, row, col = check_path(doc_type, path)
        if row is None:
            v = c.value
            out[name] = {"value": str(v.get("value") or ""), "page": int(v.get("page") or 0),
                         "quote": str(v.get("quote") or "")}
        else:
            rows = out.get(name) or []
            if row > len(rows):
                raise CorrectionError(f"{path}: the table has {len(rows)} rows")
            rows[row - 1][col] = str(c.value)
    return out


# -- quotes ---------------------------------------------------------------------

def _tight(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _contains(hay: str, needle: str) -> bool:
    n = squash(needle)
    return bool(n) and (n in squash(hay) or _tight(n) in _tight(hay))


def find_quote(parsed, value: str, page: int) -> tuple[int, str] | None:
    """The line of the page text that holds value, on the cited page first,
    then on any page. None when the value isn't printed anywhere."""
    if parsed is None or not squash(value):
        return None
    pages = sorted(parsed.pages, key=lambda p: (p.number != page, p.number))
    for p in pages:
        for line in p.text.splitlines():
            if _contains(line, value):
                return p.number, squash(line)
    return None


def fix_quote(doc_type: str, name: str, new: dict, parsed) -> dict:
    """When a reviewer changes a figure but not its quote, point the quote at
    the line where the new value is printed. The check that the figure is on
    its page still runs afterwards; this only saves typing."""
    spec = next(f for f in FIELDS[doc_type] if f.name == name)
    value = new.get("value") or ""
    if spec.kind not in FIGURE_KINDS or not squash(value) or _contains(new.get("quote") or "", value):
        return new
    hit = find_quote(parsed, value, int(new.get("page") or 0))
    if hit is None:
        return new
    return {**new, "page": hit[0], "quote": hit[1]}


# -- second review ------------------------------------------------------------------

def _money(path: str, doc_type: str, v) -> Decimal | None:
    name, row, col = check_path(doc_type, path)
    if row is None:
        spec = next(f for f in FIELDS[doc_type] if f.name == name)
        if spec.kind != MONEY:
            return None
        text = (v or {}).get("value") if isinstance(v, dict) else v
        return parse_money(text) if text else None
    if col not in MONEY_CELLS:
        return None
    return parse_amount_or_zero(v) if v else None


def needs_second_review(doc_type: str, corrections: dict[str, Correction], threshold: Decimal) -> list[str]:
    """Paths of corrected money values where the old or the new amount is at
    least threshold. The design asks a second PM Controls Manager to approve
    those, because one wrong keystroke there moves a contract value."""
    out = []
    for path, c in corrections.items():
        amounts = [a for a in (_money(path, doc_type, c.model_value), _money(path, doc_type, c.value))
                   if a is not None]
        if amounts and max(abs(a) for a in amounts) >= threshold:
            out.append(path)
    return sorted(out)


# -- which fields a failed check is about ----------------------------------------------

CHECK_FIELDS = {
    "schedule total = contract value": ["contract_value", "schedule_total"],
    "line table present": ["lines"],
    "every line has an amount": ["lines"],
    "line numbers are unique": ["lines"],
    "lines sum to the total": ["lines", "schedule_total", "amount"],
    "quantity x unit price = amount": ["lines"],
    "table parse agrees with the extracted lines": ["lines", "schedule_total", "amount"],
    "dates are in order": ["executed", "start_date", "completion", "substantial_completion"],
    "retainage is a percentage": ["retainage_pct"],
    "vendor resolves to one vendor": ["vendor_name", "vendor_id", "vendor_license"],
    "not already published from another file": ["contract_number", "co_number"],
    "prior sum + this change = new sum": ["contract_value_prior", "amount", "revised_contract_value"],
    "original + previously approved = prior sum": ["original_contract_value", "prior_approved_changes",
                                                   "contract_value_prior"],
    "revised completion = original + days": ["original_completion", "prior_approved_days", "schedule_days",
                                             "revised_completion"],
    "status read from the approval block": ["status"],
    "a decided change order has a decision date": ["status", "status_date"],
    "a pending change order has no decision date": ["status", "status_date"],
    "its contract is published": ["contract_number"],
    "original sum = the contract's value": ["original_contract_value"],
    "original completion = the contract's": ["original_completion"],
    "previously approved changes = approved COs on file": ["prior_approved_changes"],
    "previously approved days = approved COs on file": ["prior_approved_days"],
    "vendor is the contract's vendor": ["vendor_name"],
    "budget total = approved budget": ["budget", "budget_total"],
    "budget lines present": ["budget_lines"],
    "budget lines sum to the total": ["budget_lines", "budget_total"],
    "table parse agrees with the budget lines": ["budget_lines", "budget_total"],
    "milestone dates parse": ["milestones"],
}


def related_fields(doc_type: str, check: str, detail: str) -> set[str]:
    """Fields and tables a failed check points at, to highlight them."""
    known = set(field_names(doc_type)) | set(TABLES[doc_type])
    names = {n for n in CHECK_FIELDS.get(check, []) if n in known}
    words = set(re.findall(r"[a-z_]+", detail or ""))
    return names | (words & known)
