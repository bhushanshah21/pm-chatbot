"""Stages 6 to 8 for a batch of matched documents: extract, validate, publish.

    results = run_extraction(docs, extractor, ledger, publisher)

Order matters for the checks. Every document is extracted first (the model
calls don't depend on each other), then validated and published in this
order: project summaries, contracts, change orders by issue date. So a
change order is checked against its contract and against the change orders
approved on it before it was issued, which are by then in the ledger.

A document is published only when every check passes. Anything else (no
usable answer from the model, a malformed answer, a failed check) goes to
review with its reasons, and nothing from it is published. This module has
no database code: a publisher callback writes to the database, and without
one the run is a dry run that only fills the in-memory ledger.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Callable

from pm_advisor.extract import records as rec_mod
from pm_advisor.extract.build import Extraction, SchemaError, build
from pm_advisor.extract.checks import CheckReport, MatchContext, validate
from pm_advisor.extract.client import ExtractionError, ExtractionResponse, Extractor
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.records import Records

STAGE = "field_extract"
STAGE_VERSION_BASE = "field_extract/1"
PUBLISHED, IN_REVIEW = "published", "in_review"
ORDER = {"project_summary": 0, "subcontract": 1, "work_order": 1, "change_order": 2}
# The design's 2% random audit of published documents: a fixed share of
# files, picked by hash so the same file is always picked.
AUDIT_ONE_IN = 50


@dataclass
class ExtractInput:
    rel_path: str
    sha256: str
    doc_type: str
    parsed: object                    # textlayer.ParsedDocument (pages and tables)
    ctx: MatchContext


@dataclass
class ExtractResult:
    doc: ExtractInput
    response: ExtractionResponse | None = None
    extraction: Extraction | None = None
    report: CheckReport | None = None
    records: Records | None = None
    status: str = IN_REVIEW
    reasons: list[str] = field(default_factory=list)
    error: str | None = None          # the model gave no usable answer
    input_key: str = ""               # the model asked for (stage run key)

    @property
    def audit(self) -> bool:
        return int(self.doc.sha256[:8], 16) % AUDIT_ONE_IN == 0

    def validate_json(self) -> dict:
        out = self.report.to_json() if self.report else {"score": 0.0, "passed": False, "checks": []}
        return {**out, "document_status": self.status, "document_reasons": self.reasons,
                "audit_sample": self.audit, "model_notes": self.extraction.notes if self.extraction else None}


def pages_of(parsed) -> list[tuple[int, str]]:
    return [(p.number, p.text) for p in parsed.pages]


def _extract(doc: ExtractInput, extractor: Extractor) -> ExtractResult:
    res = ExtractResult(doc)
    try:
        res.response = extractor.extract(doc.doc_type, pages_of(doc.parsed), doc.sha256)
        res.extraction = build(doc.doc_type, res.response.output)
    except (ExtractionError, SchemaError) as exc:
        res.error = str(exc)
        res.reasons = [f"extraction: {exc}"]
    return res


def _issue_date(res: ExtractResult) -> dt.date:
    ex = res.extraction
    return (ex.get("issued") if ex else None) or dt.date.max


def _records(res: ExtractResult, ledger: Ledger) -> Records:
    ex, ctx = res.extraction, res.doc.ctx
    if res.doc.doc_type == "project_summary":
        return rec_mod.project_records(ex)
    if res.doc.doc_type == "change_order":
        return rec_mod.change_order_records(ex, ctx.project_id, ctx.contract_id)
    vendor = ledger.resolve_vendor(ex.get("vendor_name"), ex.get("vendor_id"), ex.get("vendor_license"))
    return rec_mod.contract_records(ex, ctx.project_id, vendor)


def evaluate(res: ExtractResult, ledger: Ledger) -> ExtractResult:
    """Run every check on res.extraction and build its rows. Sets status to
    published when all pass, and to in_review with the reasons otherwise.
    The review screen calls this on a reviewer's corrected answer too."""
    doc = res.doc
    res.status, res.reasons = IN_REVIEW, list(res.reasons)
    if res.extraction is not None:
        res.report = validate(res.extraction, doc.parsed, doc.ctx, ledger)
        # Rows are built either way, so a reviewer (and the eval) sees what
        # would have been published; they are written only when every check passed.
        try:
            res.records = _records(res, ledger)
        except (KeyError, TypeError, ValueError) as exc:
            res.report.add("rows can be built", False, f"{type(exc).__name__}: {exc}")
        if res.report.passed:
            res.status = PUBLISHED
        else:
            res.reasons = res.report.reasons
    return res


def _validate_and_publish(res: ExtractResult, ledger: Ledger, publisher) -> None:
    doc = res.doc
    evaluate(res, ledger)
    if publisher is not None:
        publisher(res)               # writes the runs, and the rows when published
    if res.status == PUBLISHED:
        rec_mod.apply_to_ledger(res.records, ledger, doc.ctx.document_id)


def run_extraction(docs: list[ExtractInput], extractor: Extractor, ledger: Ledger,
                   publisher: Callable[[ExtractResult], None] | None = None) -> list[ExtractResult]:
    results = [_extract(d, extractor) for d in docs]
    results.sort(key=lambda r: (ORDER.get(r.doc.doc_type, 3), _issue_date(r), r.doc.rel_path))
    for res in results:
        _validate_and_publish(res, ledger, publisher)
    return results


def inputs_from_step2(step2_results) -> list[ExtractInput]:
    """The files step 2 matched, from its DocumentResult objects (dry runs)."""
    out = []
    for r in step2_results:
        if r.status != "matched" or r.doc_type not in ORDER:
            continue
        out.append(ExtractInput(r.rel_path, r.sha256, r.doc_type, r.parsed,
                                MatchContext(r.project_id, r.contract_id, r.co_id)))
    return out
