"""Stage 7, validate and score: rule checks on one extracted document.

Every check is a yes or no. The confidence score is the share that pass, and
a document is published only when all of them pass; anything else goes to
the review queue with the failed checks as its reasons. The checks are the
design's validation rules plus the failure-mode safeguards:

  * every required field is present and every value parses;
  * every figure (amount, date, number, ID, status) appears word for word
    inside its quote, and the quote on its cited page; text fields appear
    on their page word by word;
  * the numbers on the page agree with each other: lines sum to the total,
    quantity x unit price = amount, prior + this CO = new sum, original +
    previously approved = prior sum, revised completion = original + days;
  * a second, model-free reading of the line table (stage 5) agrees with
    the model's lines, row for row;
  * the numbers agree with the database: a CO's original value and
    completion are its contract's, and its "previously approved" figures are
    the COs already approved on that contract;
  * the IDs on the page agree with the project, contract and CO the file was
    matched to in step 2, and the vendor resolves to one vendor;
  * a change order's status comes from its approval block, and a decided CO
    has a decision date;
  * nothing already published from another file is overwritten.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal

from pm_advisor.extract.build import Extraction
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.schemas import FIGURE_KINDS
from pm_advisor.ingest.normalize import name_key, squash
from pm_advisor.ingest.tables import budget_table, line_table

STAGE = "validate"
STAGE_VERSION = "validate/1"
CENT = Decimal("0.01")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_json(self) -> dict:
        return {"check": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class CheckReport:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name, bool(ok), "" if ok else detail))
        return bool(ok)

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    @property
    def passed(self) -> bool:
        return not self.failed

    @property
    def score(self) -> float:
        return round(sum(c.ok for c in self.checks) / len(self.checks), 3) if self.checks else 0.0

    @property
    def reasons(self) -> list[str]:
        return [f"{c.name}: {c.detail}" if c.detail else c.name for c in self.failed]

    def to_json(self) -> dict:
        return {"score": self.score, "passed": self.passed, "checks": [c.to_json() for c in self.checks]}


@dataclass(frozen=True)
class MatchContext:
    """Where step 2 put the file."""
    project_id: str
    contract_id: str | None = None
    co_id: str | None = None
    document_id: str | None = None     # this file's documents row, when there is one


# -- the page ---------------------------------------------------------------

def _tight(s: str) -> str:
    return re.sub(r"\s+", "", s)


class PageText:
    """Each page's text, plus each table cell, ready for substring checks."""

    def __init__(self, parsed):
        self.pages: dict[int, str] = {}
        for p in parsed.pages:
            cells = [" ".join(r.cells) for t in parsed.tables for r in t.rows if r.page == p.number]
            cells += [" ".join(t.header) for t in parsed.tables if t.pages and t.pages[0] == p.number]
            self.pages[p.number] = squash(p.text + "\n" + "\n".join(cells))
        self.tight = {n: _tight(t) for n, t in self.pages.items()}
        self.words = {n: set(re.findall(r"[a-z0-9]+", t.lower())) for n, t in self.pages.items()}

    def has(self, page: int, span: str) -> bool:
        if page not in self.pages:
            return False
        s = squash(span)
        return bool(s) and (s in self.pages[page] or _tight(s) in self.tight[page])

    def has_words(self, page: int, text: str) -> bool:
        if page not in self.pages:
            return False
        words = re.findall(r"[a-z0-9]+", (text or "").lower())
        return bool(words) and all(w in self.words[page] for w in words)


def check_fields(ex: Extraction, page_text: PageText, rep: CheckReport) -> None:
    missing = [n for n, f in ex.fields.items() if f.spec.required and not f.present]
    rep.add("required fields present", not missing, "missing " + ", ".join(missing))
    bad = [f"{n} ({f.raw!r})" for n, f in ex.fields.items() if f.parse_error]
    rep.add("values parse", not bad, "can't read " + ", ".join(bad))
    not_found = []
    for name, f in ex.fields.items():
        if not f.present:
            continue
        if f.spec.kind in FIGURE_KINDS:
            in_quote = squash(f.raw) in squash(f.quote) or _tight(squash(f.raw)) in _tight(f.quote)
            if not (in_quote and page_text.has(f.page, f.quote) and page_text.has(f.page, f.raw)):
                not_found.append(f"{name} {f.raw!r} on page {f.page}")
        elif not page_text.has_words(f.page, f.raw):
            not_found.append(f"{name} on page {f.page}")
    rep.add("figures appear word for word on their page", not not_found, "; ".join(not_found))


def _eq(a: Decimal | None, b: Decimal | None) -> bool:
    return a is not None and b is not None and a.quantize(CENT) == b.quantize(CENT)


def _fmt(d) -> str:
    return "none" if d is None else (f"{d:,.2f}" if isinstance(d, Decimal) else str(d))


def check_lines(ex: Extraction, rep: CheckReport, total_field: str, parsed, doc_type: str) -> None:
    lines = ex.lines
    if not rep.add("line table present", bool(lines), "no lines extracted"):
        return
    amounts = [ln.amount for ln in lines]
    rep.add("every line has an amount", all(a is not None for a in amounts),
            "lines without an amount: " + ", ".join(ln.item for ln in lines if ln.amount is None))
    items = [ln.item for ln in lines]
    rep.add("line numbers are unique", len(set(items)) == len(items), "repeated line numbers")
    total = ex.get(total_field)
    line_sum = sum((a for a in amounts if a is not None), Decimal("0"))
    rep.add("lines sum to the total", _eq(line_sum, total),
            f"lines sum to {_fmt(line_sum)}, total is {_fmt(total)}")
    wrong = [ln.item for ln in lines if ln.quantity is not None and ln.unit_price is not None
             and ln.amount is not None and not _eq(ln.quantity * ln.unit_price, ln.amount)]
    rep.add("quantity x unit price = amount", not wrong, "lines " + ", ".join(wrong))
    # Second reading of the same table, straight from the PDF's table structure.
    table_amounts, table_total = line_table(parsed, doc_type)
    if table_amounts is None:
        rep.add("table parse agrees with the extracted lines", False, "the line table wasn't found in the PDF")
        return
    agree = len(table_amounts) == len(amounts) and all(_eq(a, b) for a, b in zip(table_amounts, amounts))
    rep.add("table parse agrees with the extracted lines", agree and _eq(table_total, total),
            f"table parse has {len(table_amounts)} lines totalling {_fmt(table_total)}, "
            f"model has {len(amounts)} totalling {_fmt(total)}")


def _ids(ex: Extraction, ctx: MatchContext, rep: CheckReport, pairs) -> None:
    wrong = [f"{name} {ex.get(name)}, matched {want}" for name, want in pairs
             if want is not None and ex.get(name) != want]
    rep.add("IDs agree with the matched project and contract", not wrong, "; ".join(wrong))


# -- per document type --------------------------------------------------------

def check_contract(ex: Extraction, parsed, ctx: MatchContext, ledger: Ledger) -> CheckReport:
    rep = CheckReport()
    page_text = PageText(parsed)
    check_fields(ex, page_text, rep)
    _ids(ex, ctx, rep, [("project_number", ctx.project_id), ("contract_number", ctx.contract_id)])
    value, sched = ex.get("contract_value"), ex.get("schedule_total")
    rep.add("schedule total = contract value", _eq(value, sched),
            f"contract value {_fmt(value)}, schedule total {_fmt(sched)}")
    check_lines(ex, rep, "schedule_total", parsed, ex.doc_type)
    start, end, executed = ex.get("start_date"), ex.get("completion"), ex.get("executed")
    rep.add("dates are in order", start is not None and end is not None and start <= end
            and (executed is None or executed <= end), f"executed {executed}, start {start}, completion {end}")
    pct = ex.get("retainage_pct")
    rep.add("retainage is a percentage", pct is None or 0 <= pct <= 100, f"retainage {pct}")
    res = ledger.resolve_vendor(ex.get("vendor_name"), ex.get("vendor_id"), ex.get("vendor_license"))
    rep.add("vendor resolves to one vendor", res.vendor_id is not None and not res.conflict,
            res.conflict or "no vendor")
    existing = ledger.contracts.get(ctx.contract_id or "")
    rep.add("not already published from another file",
            existing is None or existing.document_id in (None, ctx.document_id),
            f"{ctx.contract_id} is already published from another file; a person decides which is current")
    return rep


def check_change_order(ex: Extraction, parsed, ctx: MatchContext, ledger: Ledger) -> CheckReport:
    rep = CheckReport()
    page_text = PageText(parsed)
    check_fields(ex, page_text, rep)
    _ids(ex, ctx, rep, [("project_number", ctx.project_id), ("contract_number", ctx.contract_id),
                        ("co_number", ctx.co_id)])
    check_lines(ex, rep, "amount", parsed, "change_order")

    amount, prior, revised = ex.get("amount"), ex.get("contract_value_prior"), ex.get("revised_contract_value")
    original, prev = ex.get("original_contract_value"), ex.get("prior_approved_changes")
    rep.add("prior sum + this change = new sum", prior is not None and amount is not None
            and _eq(prior + amount, revised), f"{_fmt(prior)} + {_fmt(amount)} vs {_fmt(revised)}")
    rep.add("original + previously approved = prior sum", original is not None and prev is not None
            and _eq(original + prev, prior), f"{_fmt(original)} + {_fmt(prev)} vs {_fmt(prior)}")

    days, prev_days = ex.get("schedule_days"), ex.get("prior_approved_days")
    orig_done, new_done = ex.get("original_completion"), ex.get("revised_completion")
    if orig_done and new_done and days is not None:
        expected = orig_done + dt.timedelta(days=(prev_days or 0) + days)
        rep.add("revised completion = original + days", new_done == expected,
                f"{orig_done} + {(prev_days or 0) + days} days is {expected}, printed {new_done}")

    status, status_date, issued = ex.get("status"), ex.get("status_date"), ex.get("issued")
    sf = ex.fields["status"]
    rep.add("status read from the approval block",
            status is not None and "status" in sf.quote.lower() and sf.raw.strip().upper() in sf.quote.upper(),
            f"status {sf.raw!r} from {sf.quote!r}")
    if status in ("Approved", "Rejected"):
        rep.add("a decided change order has a decision date",
                status_date is not None and (issued is None or status_date >= issued),
                f"{status} with decision date {status_date}, issued {issued}")
    elif status == "Pending":
        rep.add("a pending change order has no decision date", status_date is None, f"date {status_date}")

    contract = ledger.contracts.get(ctx.contract_id or "")
    if rep.add("its contract is published", contract is not None,
               f"{ctx.contract_id} isn't published yet, so the figures can't be checked against it"):
        rep.add("original sum = the contract's value", _eq(original, contract.contract_value),
                f"printed {_fmt(original)}, contract {_fmt(contract.contract_value)}")
        if orig_done and contract.completion:
            rep.add("original completion = the contract's", orig_done == contract.completion,
                    f"printed {orig_done}, contract {contract.completion}")
        known, known_days = ledger.approved_before(contract.contract_id, issued, exclude=ctx.co_id)
        rep.add("previously approved changes = approved COs on file", _eq(prev, known),
                f"printed {_fmt(prev)}, approved COs on file before {issued} total {_fmt(known)}")
        if prev_days is not None:
            rep.add("previously approved days = approved COs on file", prev_days == known_days,
                    f"printed {prev_days}, on file {known_days}")
        vendor = ledger.vendors.get(contract.vendor_id)
        name = ex.get("vendor_name")
        if vendor is not None and name:
            rep.add("vendor is the contract's vendor", name_key(name) in vendor.keys(),
                    f"{name}, contract vendor {vendor.canonical_name}")

    existing = ledger.change_orders.get(ctx.co_id or "")
    if existing is not None and existing.document_id not in (None, ctx.document_id):
        rep.add("not already published from another file", False,
                f"{ctx.co_id} is already published from another file"
                + (f" with status {existing.status}; a status change is confirmed by a person before it "
                   "moves a contract value" if existing.status != status else ""))
    else:
        rep.add("not already published from another file", True)
    return rep


def check_project(ex: Extraction, parsed, ctx: MatchContext, ledger: Ledger) -> CheckReport:
    rep = CheckReport()
    page_text = PageText(parsed)
    check_fields(ex, page_text, rep)
    _ids(ex, ctx, rep, [("project_number", ctx.project_id)])
    budget, total = ex.get("budget"), ex.get("budget_total")
    rep.add("budget total = approved budget", _eq(budget, total), f"{_fmt(budget)} vs {_fmt(total)}")
    lines = [b.budget for b in ex.budget_lines]
    if rep.add("budget lines present", bool(lines) and all(b is not None for b in lines),
               "no budget lines, or a line without an amount"):
        rep.add("budget lines sum to the total", _eq(sum(lines, Decimal("0")), total),
                f"lines sum to {_fmt(sum(lines, Decimal('0')))}, total {_fmt(total)}")
        table, table_total = budget_table(parsed)
        rep.add("table parse agrees with the budget lines", table is not None and len(table) == len(lines)
                and all(_eq(a, b) for a, b in zip(table, lines)) and _eq(table_total, total),
                "the budget table read from the PDF differs from the model's lines")
    rep.add("milestone dates parse", all(m.date is not None for m in ex.milestones),
            "milestones without a date: " + ", ".join(m.name for m in ex.milestones if m.date is None))
    start, done = ex.get("start_date"), ex.get("substantial_completion")
    rep.add("dates are in order", start is None or done is None or start <= done, f"{start} to {done}")
    return rep


CHECKERS = {
    "subcontract": check_contract,
    "work_order": check_contract,
    "change_order": check_change_order,
    "project_summary": check_project,
}


def validate(ex: Extraction, parsed, ctx: MatchContext, ledger: Ledger) -> CheckReport:
    return CHECKERS[ex.doc_type](ex, parsed, ctx, ledger)
