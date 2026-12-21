"""Scoring helpers and go-live gates, shared by every eval.

Step 1 uses the access gate. The field and table scorers are here so step 3
(extraction) can be scored against manifest.json the day it produces output;
they are tested now on the ground truth itself and on planted errors.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

# Gates from the design doc's Evaluation section.
GATES = {
    "field_accuracy_amounts_ids": 0.99,
    "field_accuracy_other": 0.97,
    "table_row_count": 1.00,
    "table_cell_match": 0.99,
    "project_match": 1.00,
    "retrieval_recall_at_5": 0.90,
    "answer_accuracy": 0.95,
    "answers_cited": 1.00,
    "access_leaks": 0,          # a count, not a rate: any leak blocks release
}


def normalize(value: Any) -> Any:
    """Compare amounts to the cent and dates as ISO strings."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except InvalidOperation:
            return value
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()[:10]
    if isinstance(value, str):
        return value.strip()
    return value


@dataclass
class FieldScore:
    correct: int = 0
    total: int = 0
    errors: list[tuple[str, str, Any, Any]] = field(default_factory=list)  # key, field, expected, got

    @property
    def accuracy(self) -> float:
        return 1.0 if self.total == 0 else self.correct / self.total


def score_fields(
    expected: Iterable[Mapping[str, Any]],
    actual: Iterable[Mapping[str, Any]],
    key: str,
    fields: Iterable[str],
) -> dict[str, FieldScore]:
    """Per-field accuracy of actual against expected, matched on key.

    A record missing from actual counts as wrong for every field.
    """
    fields = list(fields)
    got = {normalize(r[key]): r for r in actual}
    scores = {f: FieldScore() for f in fields}
    for exp in expected:
        k = normalize(exp[key])
        act = got.get(k)
        for f in fields:
            s = scores[f]
            s.total += 1
            want = normalize(exp.get(f))
            have = normalize(act.get(f)) if act is not None else "<missing record>"
            if want == have:
                s.correct += 1
            else:
                s.errors.append((str(k), f, want, have))
    return scores
