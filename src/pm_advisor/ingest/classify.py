"""Stage 3, classify: project summary, subcontract, work order or change order.

Two signals, title words first:
  * the title near the top of page 1 ("SUBCONTRACT AGREEMENT", "CHANGE ORDER");
  * the folder and file name ("02_contracts/SC-2401-01_...").

Both agreeing is a confident result. A title alone is good enough for this
stage (stage 4 still needs the path to agree before anything goes live). A
title that contradicts the folder, or a folder with no title, goes to review.
The design's small LLM tie-breaker is not built yet; ties go to review.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pm_advisor.ingest.paths import PathEvidence
from pm_advisor.ingest.textlayer import ParsedDocument

STAGE = "classify"
STAGE_VERSION = "classify/1"
THRESHOLD = 0.8

# Checked against the first lines of page 1, case-sensitive: these titles are
# set in capitals, while the same words appear in body text in lower case.
HEAD_LINES = 6
TITLES = (
    (re.compile(r"\bSUBCONTRACT WORK ORDER\b"), "work_order", "B"),
    (re.compile(r"\bSUBCONTRACT AGREEMENT\b"), "subcontract", "A"),
    (re.compile(r"\bCHANGE ORDER\b"), "change_order", None),
    (re.compile(r"\bPROJECT SUMMARY\b"), "project_summary", None),
)

# Subcontracts and work orders share a folder; the title tells them apart.
FAMILY = {"project_summary": "project_summary", "subcontract": "contract",
          "work_order": "contract", "change_order": "change_order"}


@dataclass
class Classification:
    doc_type: str                     # project_summary | subcontract | work_order | change_order | other
    layout_variant: str | None        # A article subcontract, B work order
    confidence: float
    title: str | None
    path_family: str | None
    reasons: list[str] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return self.confidence < THRESHOLD

    def to_json(self) -> dict:
        return {"doc_type": self.doc_type, "layout_variant": self.layout_variant,
                "confidence": self.confidence, "title": self.title,
                "path_family": self.path_family, "reasons": self.reasons}


def _title(doc: ParsedDocument) -> tuple[str | None, list[tuple[str, str | None]]]:
    if not doc.pages:
        return None, []
    head = "\n".join(doc.pages[0].text.splitlines()[:HEAD_LINES])
    hits = []
    for pattern, doc_type, layout in TITLES:
        m = pattern.search(head)
        if m and doc_type not in [h[0] for h in hits]:
            hits.append((doc_type, layout))
            title = m.group(0)
    return (title if hits else None), hits


def classify(doc: ParsedDocument, path: PathEvidence) -> Classification:
    title, hits = _title(doc)
    family = path.family
    reasons: list[str] = []
    if path.family_conflict:
        reasons.append(f"folder and file name suggest different document types ({', '.join(path.family_conflict)})")
        family = None

    if len(hits) > 1:
        return Classification("other", None, 0.3, title, family,
                              reasons + [f"page 1 has more than one title: {', '.join(h[0] for h in hits)}"])
    if hits:
        doc_type, layout = hits[0]
        if family is None:
            conf = 0.9 if not reasons else 0.6
            return Classification(doc_type, layout, conf, title, family, reasons)
        if FAMILY[doc_type] == family:
            return Classification(doc_type, layout, 0.98, title, family, reasons)
        return Classification(doc_type, layout, 0.4, title, family,
                              reasons + [f"title says {doc_type}, folder or file name says {family}"])
    if family:
        return Classification("other", None, 0.5, None, family,
                              reasons + [f"no title found on page 1; only the path suggests {family}"])
    return Classification("other", None, 0.0, None, None,
                          reasons + ["no title found on page 1 and nothing in the path"])
