"""Turn the model's printed strings into typed values and table rows.

Nothing here decides whether a value is right; pm_advisor.extract.checks
does. A value that can't be parsed stays None with parse_error set, and the
"required fields present and parsed" check catches it.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pm_advisor.extract.schemas import DATE, FIELDS, ID, INT, MONEY, PERCENT, STATUS, TABLES, TEXT, FieldSpec
from pm_advisor.ingest.normalize import (
    parse_amount_or_zero, parse_date, parse_int, parse_money, parse_percent, parse_quantity, squash,
)

STATUS_WORDS = {"APPROVED": "Approved", "PENDING": "Pending", "REJECTED": "Rejected"}


def parse_status(text: str | None) -> str | None:
    words = [w for w in STATUS_WORDS if w in (text or "").upper()]
    return STATUS_WORDS[words[0]] if len(words) == 1 else None


def clean_text(text: str | None) -> str | None:
    s = squash(text)
    return s or None


PARSERS = {
    MONEY: parse_money, DATE: parse_date, PERCENT: parse_percent, INT: parse_int,
    ID: lambda s: squash(s) or None, TEXT: clean_text, STATUS: parse_status,
}


@dataclass
class FieldValue:
    spec: FieldSpec
    raw: str
    page: int
    quote: str
    value: Any = None

    @property
    def present(self) -> bool:
        return bool(self.raw.strip())

    @property
    def parse_error(self) -> bool:
        return self.present and self.value is None


@dataclass
class Line:
    item: str
    description: str
    quantity: Decimal | None
    unit: str | None
    unit_price: Decimal | None
    amount: Decimal | None
    page: int
    raw: dict


@dataclass
class Milestone:
    seq: int
    name: str
    date: dt.date | None
    page: int
    raw: dict


@dataclass
class BudgetLine:
    line_no: int
    cost_code: str | None
    description: str
    budget: Decimal | None
    committed: Decimal | None
    page: int
    raw: dict


@dataclass
class Extraction:
    doc_type: str
    fields: dict[str, FieldValue]
    lines: list[Line] = field(default_factory=list)
    milestones: list[Milestone] = field(default_factory=list)
    budget_lines: list[BudgetLine] = field(default_factory=list)
    notes: str = ""

    def __getitem__(self, name: str) -> Any:
        """Typed value of a field, None when absent or unparsable."""
        return self.fields[name].value

    def get(self, name: str, default=None):
        fv = self.fields.get(name)
        return default if fv is None or fv.value is None else fv.value


class SchemaError(ValueError):
    """The output doesn't have the shape of the schema."""


def _cited(raw: Any, name: str) -> tuple[str, int, str]:
    if not isinstance(raw, dict) or not {"value", "page", "quote"} <= set(raw):
        raise SchemaError(f"field {name} is not a {{value, page, quote}} object")
    try:
        page = int(raw["page"])
    except (TypeError, ValueError):
        raise SchemaError(f"field {name} has no page number") from None
    return str(raw["value"] or ""), page, str(raw["quote"] or "")


def _line(raw: dict, doc_type: str) -> Line:
    item = squash(raw.get("item"))
    return Line(item=item, description=squash(raw.get("description")),
                quantity=parse_quantity(raw.get("quantity")), unit=squash(raw.get("unit")) or None,
                unit_price=parse_money(raw.get("unit_price")), amount=parse_money(raw.get("amount")),
                page=int(raw.get("page") or 0), raw=raw)


def build(doc_type: str, output: dict) -> Extraction:
    """Typed view of one model output. Raises SchemaError on a malformed one."""
    if not isinstance(output, dict):
        raise SchemaError("output is not an object")
    fields = {}
    for spec in FIELDS[doc_type]:
        if spec.name not in output:
            raise SchemaError(f"field {spec.name} is missing")
        raw, page, quote = _cited(output[spec.name], spec.name)
        value = PARSERS[spec.kind](raw) if raw.strip() else None
        fields[spec.name] = FieldValue(spec, raw, page, quote, value)
    ex = Extraction(doc_type, fields, notes=str(output.get("notes") or ""))
    for table in TABLES[doc_type]:
        rows = output.get(table)
        if not isinstance(rows, list):
            raise SchemaError(f"table {table} is missing")
        if table == "lines":
            ex.lines = [_line(r, doc_type) for r in rows]
        elif table == "milestones":
            ex.milestones = [Milestone(i, squash(r.get("name")), parse_date(r.get("date")),
                                       int(r.get("page") or 0), r) for i, r in enumerate(rows, start=1)]
        elif table == "budget_lines":
            ex.budget_lines = [BudgetLine(i, squash(r.get("cost_code")) or None, squash(r.get("description")),
                                          parse_amount_or_zero(r.get("budget")),
                                          parse_amount_or_zero(r.get("committed")),
                                          int(r.get("page") or 0), r) for i, r in enumerate(rows, start=1)]
    return ex
