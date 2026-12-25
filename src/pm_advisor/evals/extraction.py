"""Score stages 6 to 8 against manifest.json.

  * field accuracy: each extracted value equals the manifest's (amounts to
    the cent, dates as ISO), split into amounts and IDs (gate 99%) and other
    fields (gate 97%), per document type;
  * tables: schedule of values, pricing schedule and CO line items, plus a
    project summary's budget lines and milestones: row count (gate 100%) and
    cells (gate 99%);
  * vendors: the same vendor on different contracts resolves to one vendor
    ID, different vendors to different IDs, and a printed vendor ID is kept;
  * point in time: from what was published, every contract's value on the
    day before and the day of each approved change order, and its current
    value and completion date, equal the manifest's;
  * publishing: how many documents were published or sent to review, and
    whether any wrong amount or ID was published (gate: none).

Scores use the rows built from every extraction, published or not, so a
document held in review still counts against accuracy.

With only_files, just those documents are scored (a live run on a sample,
the rest answered from recorded responses): their fields and tables, the
vendors of the contracts among them, and the point-in-time values of every
contract that is in the sample or has a change order in it.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable

from pm_advisor.evals.scoring import GATES, FieldScore, normalize, score_fields
from pm_advisor.extract.ledger import Ledger
from pm_advisor.ingest.normalize import squash

CONTRACT_FIELDS_AMOUNT_ID = {"project_number": "project_id", "contract_value": "contract_value",
                             "ld_per_day": "ld_per_day", "retainage_pct": "retainage_pct"}
CONTRACT_FIELDS_OTHER = {"scope": "scope", "executed": "executed", "start": "start_date",
                         "completion": "completion", "payment_terms": "payment_terms",
                         "notice_days": "notice_days", "warranty_months": "warranty_months",
                         "vendor_name": "vendor_name"}
CO_FIELDS_AMOUNT_ID = {"project_number": "project_id", "contract_number": "contract_id", "amount": "amount",
                       "contract_value_prior": "contract_value_prior",
                       "revised_contract_value": "revised_contract_value"}
CO_FIELDS_OTHER = {"issued": "issued", "reason_category": "reason_category", "title": "title",
                   "description": "description", "schedule_days": "schedule_days", "status": "status",
                   "status_date": "status_date", "decided_by": "decided_by",
                   "rejection_reason": "rejection_reason", "revised_completion": "revised_completion"}
PROJECT_FIELDS_AMOUNT_ID = {"budget": "budget", "pm_id": "pm_id"}
PROJECT_FIELDS_OTHER = {k: k for k in ("name", "location", "owner", "owner_rep", "pm_name", "superintendent",
                                       "start_date", "substantial_completion", "delivery_method",
                                       "building_type", "description")}


def _norm(v: Any) -> Any:
    if isinstance(v, str):
        return squash(v).rstrip(" .") or None
    return v


def _project(rec: dict, mapping: dict[str, str], key_from: str, key_to: str) -> dict:
    out = {key_from: rec.get(key_to)}
    for m_key, r_key in mapping.items():
        out[m_key] = _norm(rec.get(r_key))
    return out


@dataclass
class ExtractionScore:
    fields: dict[str, dict[str, FieldScore]] = field(default_factory=dict)  # class -> field -> score
    tables: dict[str, list[int]] = field(default_factory=dict)              # name -> [tables, ok, cells, ok]
    vendor_errors: list[str] = field(default_factory=list)
    as_of_checks: int = 0
    as_of_errors: list[str] = field(default_factory=list)
    status: Counter = field(default_factory=Counter)
    review: list[tuple[str, list[str]]] = field(default_factory=list)
    wrong_published: list[str] = field(default_factory=list)
    table_errors: list[str] = field(default_factory=list)

    def accuracy(self, cls: str) -> tuple[int, int]:
        scores = self.fields.get(cls, {}).values()
        return sum(s.correct for s in scores), sum(s.total for s in scores)

    @property
    def table_rows(self) -> tuple[int, int]:
        return sum(t[1] for t in self.tables.values()), sum(t[0] for t in self.tables.values())

    @property
    def table_cells(self) -> tuple[int, int]:
        return sum(t[3] for t in self.tables.values()), sum(t[2] for t in self.tables.values())

    @property
    def gates(self) -> dict[str, bool]:
        def rate(pair):
            return pair[0] / pair[1] if pair[1] else 1.0
        return {
            "amounts and IDs": rate(self.accuracy("amounts_ids")) >= GATES["field_accuracy_amounts_ids"],
            "other fields": rate(self.accuracy("other")) >= GATES["field_accuracy_other"],
            "table rows": rate(self.table_rows) >= GATES["table_row_count"],
            "table cells": rate(self.table_cells) >= GATES["table_cell_match"],
            "vendors": not self.vendor_errors,
            "point in time": self.as_of_checks > 0 and not self.as_of_errors,
            "no wrong amount or ID published": not self.wrong_published,
        }

    @property
    def passed(self) -> bool:
        return all(self.gates.values())

    def field_table(self) -> dict[str, dict[str, list[int]]]:
        """{class: {field: [correct, total]}}, for the report."""
        return {cls: {f: [s.correct, s.total] for f, s in sorted(scores.items())}
                for cls, scores in self.fields.items()}

    def errors(self) -> list[str]:
        out = []
        for cls, scores in self.fields.items():
            for s in scores.values():
                out += [f"{k} {f}: expected {w!r}, got {g!r}" for k, f, w, g in s.errors]
        return out + self.table_errors + self.vendor_errors + self.as_of_errors

    def summary(self) -> list[str]:
        def pct(pair):
            return f"{pair[0]}/{pair[1]} = {pair[0] / pair[1]:.1%}" if pair[1] else "n/a"
        lines = [
            f"field accuracy, amounts and IDs: {pct(self.accuracy('amounts_ids'))}",
            f"field accuracy, other fields:    {pct(self.accuracy('other'))}",
            f"table rows:  {pct(self.table_rows)}   table cells: {pct(self.table_cells)}",
        ]
        for name, (t, ok, c, cok) in sorted(self.tables.items()):
            lines.append(f"  {name}: rows {ok}/{t}, cells {cok}/{c}")
        lines.append(f"vendors: {'consistent' if not self.vendor_errors else f'{len(self.vendor_errors)} errors'}")
        lines.append(f"point-in-time contract values: {self.as_of_checks - len(self.as_of_errors)}"
                     f"/{self.as_of_checks} right")
        lines.append("documents: " + ", ".join(f"{n} {s}" for s, n in sorted(self.status.items())))
        lines.append(f"wrong amounts or IDs published: {len(self.wrong_published)}")
        return lines


def _add_fields(score: ExtractionScore, cls: str, expected, actual, key, mapping) -> None:
    for f, s in score_fields(expected, actual, key, mapping).items():
        prev = score.fields.setdefault(cls, {}).get(f)
        if prev is None:
            score.fields[cls][f] = s
        else:
            prev.correct += s.correct
            prev.total += s.total
            prev.errors += s.errors


def _table(score: ExtractionScore, name: str, key: str, expected: list[dict], actual: list[dict] | None,
           cols: list[str]) -> None:
    t = score.tables.setdefault(name, [0, 0, 0, 0])
    t[0] += 1
    actual = actual or []
    if len(actual) == len(expected):
        t[1] += 1
    else:
        score.table_errors.append(f"{key} {name}: {len(actual)} rows, expected {len(expected)}")
    for i, exp in enumerate(expected):
        act = actual[i] if i < len(actual) else {}
        for c in cols:
            t[2] += 1
            want, got = normalize(_norm(exp.get(c))), normalize(_norm(act.get(c)))
            if want == got:
                t[3] += 1
            else:
                score.table_errors.append(f"{key} {name} row {i + 1} {c}: expected {want!r}, got {got!r}")


def _sov(expected_rows) -> list[dict]:
    return [{"item": str(r["item"]), "description": r["description"], "quantity": r.get("quantity"),
             "unit": r.get("unit"), "unit_price": r.get("unit_price"), "amount": r["amount"]}
            for r in expected_rows]


def score_extraction(results: Iterable, manifest: dict, ledger: Ledger,
                     only_files: set[str] | None = None) -> ExtractionScore:
    """results: pipeline.ExtractResult objects. only_files: score just these."""
    score = ExtractionScore()

    def scored(path: str) -> bool:
        return only_files is None or path in only_files

    by_path = {r.doc.rel_path: r for r in results}
    for r in by_path.values():
        if not scored(r.doc.rel_path):
            continue
        score.status[r.status] += 1
        if r.status != "published":
            score.review.append((r.doc.rel_path, r.reasons))

    def rows(path):
        r = by_path.get(path)
        return r.records if r is not None and r.records is not None else None

    vendor_of: dict[str, str | None] = {}          # contract -> extracted vendor_id
    for p in manifest["projects"]:
        pid = p["project_number"]
        for c in p["contracts"]:
            _score_contract(score, c, pid, rows, scored, vendor_of)
        if not scored(p["file"]):
            continue
        rec = rows(p["file"])
        act = [] if rec is None else [rec.project]
        exp = [{"project_number": pid, **{k: _norm(p.get(k)) for k in
                                         list(PROJECT_FIELDS_AMOUNT_ID) + list(PROJECT_FIELDS_OTHER)}}]
        act = [_project(a, {**PROJECT_FIELDS_AMOUNT_ID, **PROJECT_FIELDS_OTHER}, "project_number", "project_id")
               for a in act]
        _add_fields(score, "amounts_ids", exp, act, "project_number", PROJECT_FIELDS_AMOUNT_ID)
        _add_fields(score, "other", exp, act, "project_number", PROJECT_FIELDS_OTHER)
        _table(score, "budget lines", pid,
               [{"cost_code": b.get("cost_code"), "description": b["description"], "budget": b.get("budget"),
                 "committed": b.get("committed")} for b in p.get("budget_lines", [])],
               rec.budget_lines if rec else None, ["cost_code", "description", "budget", "committed"])
        _table(score, "milestones", pid,
               [{"name": m["name"], "milestone_date": m["date"]} for m in p.get("milestones", [])],
               rec.milestones if rec else None, ["name", "milestone_date"])

    # Vendors: same manifest vendor <-> same extracted vendor ID; printed IDs kept.
    groups: dict[str, set] = defaultdict(set)
    printed = {}
    for p in manifest["projects"]:
        for c in p["contracts"]:
            if not scored(c["file"]):
                continue
            groups[c["vendor"]["vendor_id"]].add(vendor_of.get(c["contract_number"]))
            if c["layout"] == "B":
                printed[c["contract_number"]] = c["vendor"]["vendor_id"]
    seen: dict[str, str] = {}
    for mid, got in sorted(groups.items()):
        if len(got) != 1 or None in got:
            score.vendor_errors.append(f"vendor {mid} came out as {sorted(map(str, got))}")
            continue
        (vid,) = got
        if vid in seen:
            score.vendor_errors.append(f"vendors {seen[vid]} and {mid} were merged into {vid}")
        seen[vid] = mid
    for cid, vid in printed.items():
        if vendor_of.get(cid) != vid:
            score.vendor_errors.append(f"{cid}: printed vendor ID {vid}, got {vendor_of.get(cid)}")

    _score_as_of(score, manifest, ledger, scored)

    # A wrong amount or ID on a published document is the failure a PM can't see.
    published = {r.doc.rel_path for r in by_path.values() if r.status == "published"}
    file_of = {}
    for p in manifest["projects"]:
        file_of[p["project_number"]] = p["file"]
        for c in p["contracts"]:
            file_of[c["contract_number"]] = c["file"]
            for co in c["change_orders"]:
                file_of[co["co_number"]] = co["file"]
    for s in score.fields.get("amounts_ids", {}).values():
        for key, f, want, got in s.errors:
            if file_of.get(key) in published:
                score.wrong_published.append(f"{key} {f}: published {got!r}, expected {want!r}")
    return score


def _score_contract(score: ExtractionScore, c: dict, pid: str, rows, scored, vendor_of: dict) -> None:
    cid = c["contract_number"]
    rec = rows(c["file"])
    if rec is not None and rec.contract:
        vendor_of[cid] = rec.contract.get("vendor_id")
    for co in c["change_orders"]:
        if scored(co["file"]):
            _score_change_order(score, co, rows(co["file"]))
    if not scored(c["file"]):
        return
    exp = {"contract_number": cid, "project_number": pid, "vendor_name": _norm(c["vendor"]["name"]),
           **{k: _norm(c.get(k)) for k in list(CONTRACT_FIELDS_AMOUNT_ID) + list(CONTRACT_FIELDS_OTHER)
              if k not in ("project_number", "vendor_name")}}
    act = []
    if rec is not None and rec.contract:
        a = {**rec.contract, "vendor_name": rec.vendor["canonical_name"] if rec.vendor else None}
        act = [_project(a, {**CONTRACT_FIELDS_AMOUNT_ID, **CONTRACT_FIELDS_OTHER},
                        "contract_number", "contract_id")]
    _add_fields(score, "amounts_ids", [exp], act, "contract_number", CONTRACT_FIELDS_AMOUNT_ID)
    _add_fields(score, "other", [exp], act, "contract_number", CONTRACT_FIELDS_OTHER)
    # Article-style subcontracts print only item, description and value.
    cols = (["item", "description", "amount"] if c["layout"] == "A"
            else ["item", "description", "quantity", "unit", "unit_price", "amount"])
    _table(score, "schedule of values", cid, _sov(c["schedule_of_values"]),
           rec.sov_lines if rec else None, cols)


def _score_change_order(score: ExtractionScore, co: dict, rec) -> None:
    exp = {"co_number": co["co_number"], **{k: _norm(co.get(k)) for k in
                                             list(CO_FIELDS_AMOUNT_ID) + list(CO_FIELDS_OTHER)}}
    act = [] if rec is None or not rec.change_order else [
        _project(rec.change_order, {**CO_FIELDS_AMOUNT_ID, **CO_FIELDS_OTHER}, "co_number", "co_id")]
    _add_fields(score, "amounts_ids", [exp], act, "co_number", CO_FIELDS_AMOUNT_ID)
    _add_fields(score, "other", [exp], act, "co_number", CO_FIELDS_OTHER)
    _table(score, "change order lines", co["co_number"], _sov(co["line_items"]),
           [dict(x, item=str(x["item"])) for x in rec.co_line_items] if rec else None,
           ["item", "description", "quantity", "unit", "unit_price", "amount"])


def _score_as_of(score: ExtractionScore, manifest: dict, ledger: Ledger, scored=lambda path: True) -> None:
    for p in manifest["projects"]:
        for c in p["contracts"]:
            if not (scored(c["file"]) or any(scored(co["file"]) for co in c["change_orders"])):
                continue
            cid = c["contract_number"]
            original = Decimal(str(c["contract_value"]))
            approved = [co for co in c["change_orders"] if co["status"] == "Approved"]
            dates = sorted({dt.date.fromisoformat(co["status_date"]) for co in approved})
            probes = {d - dt.timedelta(days=1) for d in dates} | set(dates)
            for d in sorted(probes):
                want = original + sum((Decimal(str(co["amount"])) for co in approved
                                       if dt.date.fromisoformat(co["status_date"]) <= d), Decimal("0"))
                got = ledger.contract_value_as_of(cid, d)
                score.as_of_checks += 1
                if normalize(got) != normalize(want):
                    score.as_of_errors.append(f"{cid} on {d}: {got}, expected {want}")
            cur = ledger.current(cid)
            score.as_of_checks += 1
            want = (normalize(c["current_contract_value"]), c["current_completion"])
            got = (normalize(cur[0]), cur[1].isoformat() if cur and cur[1] else None) if cur else None
            if got != want:
                score.as_of_errors.append(f"{cid} today: {got}, expected {want}")
