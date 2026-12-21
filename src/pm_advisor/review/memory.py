"""An in-memory review store: the offline tests and the local demo.

    store = MemoryStore.from_folder(SAMPLE_DIR, projects_csv, extractor)

runs steps 2 and 3 on a folder without a database (a dry run), keeps what
was published in a ledger, and puts every document that stopped in review
into the queue, exactly as the Postgres store would see them. The behaviour
that matters (checks, approvals, audit, ground truth) lives in the service
and is the same for both stores.
"""

from __future__ import annotations

import copy
import datetime as dt
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.pipeline import ExtractResult, inputs_from_step2, run_extraction
from pm_advisor.extract.records import apply_to_ledger
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.pipeline import ingest_folder
from pm_advisor.review.corrections import Correction
from pm_advisor.review.service import OPEN_STATUSES, Action, DocState, QueueItem


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass
class MemoryStore:
    docs: dict[str, DocState] = field(default_factory=dict)
    ledger_: Ledger = field(default_factory=Ledger)
    projects: dict[str, str] = field(default_factory=dict)
    ground_truth: dict[str, dict] = field(default_factory=dict)
    actions: list[tuple[str, Action]] = field(default_factory=list)
    published: dict[str, ExtractResult] = field(default_factory=dict)

    @classmethod
    def from_folder(cls, root: Path, projects_csv: Path, extractor) -> "MemoryStore":
        catalog = Catalog.from_projects_csv(projects_csv)
        store = cls(projects={p.project_id: p.name for p in catalog.projects.values()})
        store.ledger_.projects = set(store.projects)
        step2 = ingest_folder(Path(root), catalog)
        ids = {r.sha256: str(uuid.uuid5(uuid.NAMESPACE_URL, r.sha256)) for r in step2}
        inputs = inputs_from_step2(step2)
        for i in inputs:
            i.ctx = type(i.ctx)(i.ctx.project_id, i.ctx.contract_id, i.ctx.co_id, ids[i.sha256])
        results = run_extraction(inputs, extractor, store.ledger_)
        since = _now() - dt.timedelta(days=1)
        for r in step2:
            if r.status in OPEN_STATUSES:
                store.docs[ids[r.sha256]] = DocState(
                    ids[r.sha256], r.sha256, r.rel_path, r.doc_type, r.status, r.project_id, r.contract_id,
                    r.co_id, r.match.method if r.match else None, since, since, "match", list(r.reasons),
                    [c.to_json() for c in r.match.candidates] if r.match else [], parsed=r.parsed)
        for res in results:
            d = res.doc
            state = DocState(d.ctx.document_id, d.sha256, d.rel_path, d.doc_type, res.status, d.ctx.project_id,
                             d.ctx.contract_id, d.ctx.co_id, "path", since, since,
                             "validate" if res.status != "published" else None, list(res.reasons),
                             model_output=copy.deepcopy(res.response.output) if res.response else None,
                             model=res.response.model if res.response else None, parsed=d.parsed)
            store.docs[state.document_id] = state
            if res.status == "published":
                store.published[state.document_id] = res
        return store

    # -- Store ------------------------------------------------------------------------
    def queue(self) -> list[QueueItem]:
        out = []
        for d in self.docs.values():
            if d.status not in OPEN_STATUSES:
                continue
            out.append(QueueItem(d.document_id, d.source_uri, d.doc_type, d.status, d.project_id, d.contract_id,
                                 d.co_id, d.review_stage, d.reasons, d.in_review_since, len(d.corrections),
                                 len(d.approvals())))
        return sorted(out, key=lambda q: (str(q.in_review_since), q.source_uri))

    @contextmanager
    def tx(self, lock_document: str | None = None):
        # One process, one thread in the demo and the tests: a snapshot is
        # enough to undo a call that fails half-way.
        saved = copy.deepcopy((self.docs, self.ledger_, self.ground_truth, self.actions, self.published))
        try:
            yield _MemoryTx(self)
        except BaseException:
            self.docs, self.ledger_, self.ground_truth, self.actions, self.published = saved
            raise


class _MemoryTx:
    def __init__(self, store: MemoryStore):
        self.s = store

    def load(self, document_id: str) -> DocState | None:
        d = self.s.docs.get(document_id)
        return copy.deepcopy(d) if d is not None else None

    def ledger(self) -> Ledger:
        return copy.deepcopy(self.s.ledger_)

    def known_projects(self) -> dict[str, str]:
        return dict(self.s.projects)

    def contract_project(self, contract_id: str) -> str | None:
        c = self.s.ledger_.contracts.get(contract_id)
        if c is not None:
            return c.project_id
        hits = {d.project_id for d in self.s.docs.values()
                if d.contract_id == contract_id and d.doc_type in ("subcontract", "work_order") and d.project_id}
        return hits.pop() if len(hits) == 1 else None

    def add_action(self, document_id, actor, role, action, target, old_value, new_value, note) -> int:
        a = Action(len(self.s.actions) + 1, actor, role, action, target, copy.deepcopy(old_value),
                   copy.deepcopy(new_value), note, _now())
        self.s.actions.append((document_id, a))
        d = self.s.docs[document_id]
        d.actions.append(a)
        return a.action_id

    def put_correction(self, document_id, path, model_value, value, actor, action_id) -> None:
        self.s.docs[document_id].corrections[path] = Correction(path, copy.deepcopy(value), model_value, actor, _now())

    def _touch(self, d: DocState) -> None:
        d.updated_at = _now()

    def set_match(self, document_id, project_id, contract_id, co_id, status) -> None:
        d = self.s.docs[document_id]
        d.project_id, d.contract_id, d.co_id, d.status, d.match_method = project_id, contract_id, co_id, status, "reviewer"
        self._touch(d)

    def set_status(self, document_id, status) -> None:
        d = self.s.docs[document_id]
        d.status = status
        self._touch(d)

    def publish(self, state: DocState, res: ExtractResult, output: dict, reviewers: list[str]) -> None:
        d = self.s.docs[state.document_id]
        apply_to_ledger(res.records, self.s.ledger_, state.document_id)
        d.status = "published"
        self._touch(d)
        self.s.published[state.document_id] = res
        self.s.ground_truth[state.document_id] = {
            "sha256": state.sha256, "source_uri": state.source_uri, "doc_type": state.doc_type,
            "output": copy.deepcopy(output), "corrected_paths": sorted(state.corrections),
            "reviewed_by": list(reviewers)}

    def waiting_on(self, contract_id: str, exclude: str) -> list[tuple[str, str]]:
        return sorted((d.document_id, d.source_uri) for d in self.s.docs.values()
                      if d.contract_id == contract_id and d.document_id != exclude and d.status in OPEN_STATUSES)
