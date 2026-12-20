"""Run stages 2 to 4 over a folder of PDFs laid out like the SharePoint library.

    results = ingest_folder(Path("testdata/sample-pdfs"), catalog)

Each file is read, classified and matched. The run matches project
summaries first, then contracts, then change orders, so a change order finds
a contract matched earlier in the same run. A file only goes live (status
matched) when every stage is sure; one doubt from any stage sends it to
review, and its project stays empty so nothing about it is searchable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pm_advisor.ingest import classify as classify_stage
from pm_advisor.ingest import matching as match_stage
from pm_advisor.ingest import textlayer
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.classify import Classification
from pm_advisor.ingest.ids import DEFAULT_IDS, IdPatterns
from pm_advisor.ingest.matching import IN_REVIEW, MATCHED, MatchResult
from pm_advisor.ingest.paths import PathEvidence, path_evidence
from pm_advisor.ingest.textlayer import ParsedDocument

QUARANTINED = "quarantined"
TYPE_ORDER = {"project_summary": 0, "subcontract": 1, "work_order": 1, "change_order": 2, "other": 3}


@dataclass
class DocumentResult:
    rel_path: str
    sha256: str
    size_bytes: int
    path: PathEvidence
    parsed: ParsedDocument | None = None
    classification: Classification | None = None
    match: MatchResult | None = None
    status: str = "landed"
    reasons: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def project_id(self) -> str | None:
        return self.match.project_id if self.match and self.status != IN_REVIEW else None

    @property
    def contract_id(self) -> str | None:
        return self.match.contract_id if self.match and self.status != IN_REVIEW else None

    @property
    def co_id(self) -> str | None:
        return self.match.co_id if self.match and self.status != IN_REVIEW else None

    @property
    def doc_type(self) -> str | None:
        return self.classification.doc_type if self.classification else None

    @property
    def confidence(self) -> float:
        parts = [x.confidence for x in (self.classification, self.match) if x]
        return min(parts) if parts else 0.0


def read_and_classify(root: Path, pdf: Path, ids: IdPatterns = DEFAULT_IDS) -> DocumentResult:
    rel = pdf.relative_to(root).as_posix()
    res = DocumentResult(rel, textlayer.sha256_file(pdf), pdf.stat().st_size, path_evidence(rel, ids))
    try:
        res.parsed = textlayer.read_pdf(pdf)
    except Exception as exc:  # corrupt, encrypted or not a PDF
        res.status, res.error = QUARANTINED, f"{type(exc).__name__}: {exc}"
        res.reasons.append("the file could not be read as a PDF")
        return res
    if res.parsed.pages_without_text:
        res.reasons.append("no text layer on page " + ", ".join(map(str, res.parsed.pages_without_text)))
    res.classification = classify_stage.classify(res.parsed, res.path)
    if res.classification.needs_review:
        res.reasons.extend(res.classification.reasons or ["document type is uncertain"])
    return res


def match_one(res: DocumentResult, catalog: Catalog, ids: IdPatterns = DEFAULT_IDS) -> DocumentResult:
    if res.status == QUARANTINED:
        return res
    res.match = match_stage.match_document(res.parsed, res.classification.doc_type, res.path, catalog, ids)
    res.reasons.extend(r for r in res.match.reasons if res.match.status == IN_REVIEW)
    if res.reasons:
        # Any doubt from any stage: a person decides, and the project stays empty.
        res.status = IN_REVIEW
    else:
        res.status = res.match.status
    if res.status == MATCHED:
        catalog.claim(res.doc_type, res.match.project_id, res.match.contract_id, res.match.co_id, res.sha256)
    return res


def ingest_folder(root: Path, catalog: Catalog, ids: IdPatterns = DEFAULT_IDS,
                  skip_sha256: set[str] | frozenset = frozenset()) -> list[DocumentResult]:
    """Read, classify and match every PDF under root. Updates catalog in place.

    Files whose hash is in skip_sha256 (already ingested and settled) are not
    processed again.
    """
    root = Path(root)
    results = []
    for pdf in sorted(root.rglob("*.pdf")):
        if textlayer.sha256_file(pdf) in skip_sha256:
            continue
        results.append(read_and_classify(root, pdf, ids))
    # Files in this run are decided again, so drop what they claimed before
    # (a file moved to another folder must not keep its old match).
    for res in results:
        catalog.release(res.sha256)
    results.sort(key=lambda r: (TYPE_ORDER.get(r.doc_type or "other", 3), r.rel_path))
    for res in results:
        match_one(res, catalog, ids)
    # A change order can wait on a contract that matched later in this run.
    for res in results:
        if res.status == match_stage.PENDING_LINK:
            res.reasons = []
            match_one(res, catalog, ids)
    return results
