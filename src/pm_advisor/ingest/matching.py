"""Stage 4, match to project: tie a document to its project, and a change
order to its contract.

In order of trust (design doc, "Project matching"):
  1. the path: project folder and file name;
  2. IDs printed on page 1: project, contract and change order numbers;
  3. a fuzzy match of project name, address and owner, only when page 1
     has no project number. Fuzzy results always go to a person.

A document is matched automatically only when the path and the text name the
same known project, and for contracts and change orders, the same document
number when the file name has one. Everything else goes to review with the
evidence and up to three candidate projects. A change order whose contract
has not been matched yet waits in pending_link with its project set.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.ids import DEFAULT_IDS, IdPatterns
from pm_advisor.ingest.paths import PathEvidence
from pm_advisor.ingest.textlayer import ParsedDocument

STAGE = "match"
STAGE_VERSION = "match/1"

MATCHED, IN_REVIEW, PENDING_LINK = "matched", "in_review", "pending_link"
CONTRACT_TYPES = ("subcontract", "work_order")


@dataclass
class TextEvidence:
    project_ids: list[str]
    contract_ids: list[str]
    co_ids: list[str]

    def to_json(self) -> dict:
        return {"project_ids": self.project_ids, "contract_ids": self.contract_ids, "co_ids": self.co_ids}


@dataclass
class Candidate:
    project_id: str
    score: float
    evidence: list[str]

    def to_json(self) -> dict:
        return {"project_id": self.project_id, "score": round(self.score, 3), "evidence": self.evidence}


@dataclass
class MatchResult:
    status: str                       # matched | in_review | pending_link
    project_id: str | None            # set only when the project is confirmed
    contract_id: str | None
    co_id: str | None
    method: str | None                # path | text_ids | fuzzy
    confidence: float
    reasons: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    text: TextEvidence | None = None

    def to_json(self) -> dict:
        return {"status": self.status, "project_id": self.project_id,
                "contract_id": self.contract_id, "co_id": self.co_id, "method": self.method,
                "confidence": self.confidence, "reasons": self.reasons,
                "candidates": [c.to_json() for c in self.candidates],
                "text_ids": self.text.to_json() if self.text else None}


def text_evidence(doc: ParsedDocument, ids: IdPatterns = DEFAULT_IDS) -> TextEvidence:
    """IDs printed on page 1, footer excluded. The header block is there."""
    page1 = doc.pages[0].text if doc.pages else ""
    return TextEvidence(ids.find("project", page1), ids.find("contract", page1),
                        ids.find("change_order", page1))


def _words(s: str | None) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) >= 3]


def fuzzy_candidates(doc: ParsedDocument, catalog: Catalog, limit: int = 3) -> list[Candidate]:
    """Score known projects by how much of their name, street address and
    owner appears on page 1. For a reviewer's shortlist only."""
    text = " ".join(_words(doc.pages[0].text if doc.pages else ""))
    found = set(text.split())
    out = []
    for p in catalog.projects.values():
        evidence, score = [], 0.0
        name = _words(p.name)
        if name:
            frac = sum(w in found for w in name) / len(name)
            score += 0.6 * frac
            if frac:
                evidence.append(f"name {frac:.0%}")
        street = _words((p.location or "").split(",")[0])
        if street and " ".join(street) in text:
            score += 0.25
            evidence.append("address")
        owner = _words(p.owner)
        if owner and " ".join(owner) in text:
            score += 0.15
            evidence.append("owner")
        if score >= 0.3:
            out.append(Candidate(p.project_id, score, evidence))
    out.sort(key=lambda c: (-c.score, c.project_id))
    return out[:limit]


def _review(reasons, method, text, candidates=(), contract_id=None, co_id=None, confidence=0.0):
    return MatchResult(IN_REVIEW, None, contract_id, co_id, method, confidence,
                       list(reasons), list(candidates), text)


def match_document(doc: ParsedDocument, doc_type: str, path: PathEvidence,
                   catalog: Catalog, ids: IdPatterns = DEFAULT_IDS) -> MatchResult:
    text = text_evidence(doc, ids)
    tp, pp = text.project_ids, path.project_ids

    # 1. The project. Path and text must name the same one.
    if len(tp) > 1:
        return _review([f"page 1 names more than one project: {', '.join(tp)}"], "text_ids", text,
                       [cand for cand in fuzzy_candidates(doc, catalog) if cand.project_id in tp])
    if len(pp) > 1:
        return _review([f"the path names more than one project: {', '.join(pp)}"], "path", text)
    if tp and pp and tp[0] != pp[0]:
        return _review([f"path says {pp[0]}, page 1 says {tp[0]}"], "text_ids", text,
                       [Candidate(tp[0], 0.6, ["page 1"]), Candidate(pp[0], 0.4, ["path"])])
    if tp and not pp:
        return _review([f"no project number in the path; page 1 says {tp[0]}"], "text_ids", text,
                       [Candidate(tp[0], 0.8, ["page 1"])])
    if pp and not tp:
        cands = fuzzy_candidates(doc, catalog)
        return _review([f"no project number on page 1; path says {pp[0]}"], "path", text,
                       cands or [Candidate(pp[0], 0.4, ["path"])])
    if not tp and not pp:
        cands = fuzzy_candidates(doc, catalog)
        why = "no project number in the path or on page 1"
        return _review([why + ("; fuzzy candidates only" if cands else "; no candidates")],
                       "fuzzy", text, cands)

    project_id = tp[0]
    if project_id not in catalog.projects:
        return _review([f"{project_id} is not a known project"], "path", text,
                       [Candidate(project_id, 0.5, ["path", "page 1"])])

    # 2. The document's own number, for contracts and change orders.
    contract_id = co_id = None
    if doc_type in CONTRACT_TYPES:
        own, from_path, kind = text.contract_ids, path.contract_ids, "contract"
    elif doc_type == "change_order":
        own, from_path, kind = text.co_ids, path.co_ids, "change order"
    else:
        own, from_path, kind = [], [], None
    if kind:
        if len(own) != 1:
            return _review([f"page 1 has {len(own)} {kind} numbers"], "text_ids", text,
                           [Candidate(project_id, 0.9, ["path", "page 1"])])
        if from_path and from_path != own:
            return _review([f"file name says {', '.join(from_path)}, page 1 says {own[0]}"], "text_ids",
                           text, [Candidate(project_id, 0.9, ["path", "page 1"])])
        if doc_type in CONTRACT_TYPES:
            contract_id = own[0]
        else:
            co_id = own[0]

    # 3. Is this number already claimed by another file?
    dup = None
    if doc_type == "project_summary" and catalog.summaries.get(project_id, doc.sha256) != doc.sha256:
        dup = f"{project_id} already has a project summary from another file"
    elif contract_id and contract_id in catalog.contracts and catalog.contracts[contract_id][1] != doc.sha256:
        dup = f"{contract_id} was already ingested from another file"
    elif co_id and co_id in catalog.change_orders and catalog.change_orders[co_id][1] != doc.sha256:
        dup = f"{co_id} was already ingested from another file"
    if dup:
        return _review([dup + " (a duplicate or a new version)"], "path", text,
                       [Candidate(project_id, 0.9, ["path", "page 1"])], contract_id, co_id)

    # 4. A change order links to a contract in the same project.
    if doc_type == "change_order":
        if len(text.contract_ids) != 1:
            return _review([f"page 1 has {len(text.contract_ids)} contract numbers"], "text_ids", text,
                           [Candidate(project_id, 0.9, ["path", "page 1"])], co_id=co_id)
        contract_id = text.contract_ids[0]
        linked = catalog.contracts.get(contract_id)
        if linked is None:
            return MatchResult(PENDING_LINK, project_id, contract_id, co_id, "path", 0.9,
                               [f"waiting for contract {contract_id} to be matched"], [], text)
        if linked[0] != project_id:
            return _review([f"{contract_id} belongs to {linked[0]}, not {project_id}"], "text_ids", text,
                           [Candidate(project_id, 0.5, ["path", "page 1"])], contract_id, co_id)

    return MatchResult(MATCHED, project_id, contract_id, co_id, "path", 0.99, [], [], text)
