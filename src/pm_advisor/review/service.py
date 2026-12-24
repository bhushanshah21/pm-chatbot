"""The review queue's rules, independent of the web screen and the database.

    svc = ReviewService(store, roles)
    view = svc.view(user, document_id)          # live checks on the corrected answer
    svc.save_corrections(user, document_id, view.version, {"contract_value": {...}})
    svc.approve(user, document_id, version)     # re-runs every check, publishes when all pass

What it enforces:
  * only a PM Controls Manager (asked of the RoleSource on every call) can
    read or change anything here;
  * every change is one row in the audit trail with who, when, the old and
    the new value, written in the same transaction as the change;
  * approving re-runs every step 3 check on the corrected answer against
    what is published now, and nothing is published unless all pass. A
    corrected figure must still be printed on its page, so a reviewer can't
    publish a number the document doesn't show;
  * a corrected money value at or above the threshold needs a second, different
    PM Controls Manager to approve (the design's guard against a wrong
    correction); a new correction or a new match resets the approvals;
  * a form that was opened before someone else changed the document is
    refused, so two reviewers can't overwrite each other.

The store (pm_advisor.review.store for Postgres, review.memory for tests and
the demo) does the reading and writing inside one transaction per call.
"""

from __future__ import annotations

import datetime as dt
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from pm_advisor.extract.build import SchemaError, build
from pm_advisor.extract.checks import MatchContext
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.pipeline import PUBLISHED, ExtractInput, ExtractResult, evaluate
from pm_advisor.ingest.ids import DEFAULT_IDS
from pm_advisor.review import corrections as corr
from pm_advisor.review.corrections import Correction
from pm_advisor.review.roles import PM_CONTROLS_MANAGER, RoleSource, is_reviewer

DEFAULT_SECOND_REVIEW_OVER = Decimal("100000")
OPEN_STATUSES = ("in_review", "pending_link")
CHANGES = ("correct", "reassign")


class ReviewError(Exception):
    """A refused request, with a message for the reviewer."""


class Forbidden(ReviewError):
    pass


class NotFound(ReviewError):
    pass


class Conflict(ReviewError):
    pass


@dataclass
class Action:
    action_id: int
    actor: str
    actor_role: str
    action: str
    target: str | None
    old_value: object
    new_value: object
    note: str | None
    at: dt.datetime


@dataclass
class DocState:
    document_id: str
    sha256: str
    source_uri: str
    doc_type: str | None
    status: str
    project_id: str | None
    contract_id: str | None
    co_id: str | None
    match_method: str | None
    updated_at: object
    in_review_since: object = None
    review_stage: str | None = None
    reasons: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    model_output: dict | None = None       # the model's answer, None until extracted
    model: str | None = None
    parsed: object = None                  # ParsedDocument from the text_layout run
    corrections: dict[str, Correction] = field(default_factory=dict)
    actions: list[Action] = field(default_factory=list)

    @property
    def version(self) -> str:
        last = self.actions[-1].action_id if self.actions else 0
        stamp = self.updated_at.isoformat() if hasattr(self.updated_at, "isoformat") else str(self.updated_at)
        return f"{last}:{self.status}:{stamp}"

    def approvals(self) -> list[str]:
        """Who approved since the last correction or new match."""
        since = max((a.action_id for a in self.actions if a.action in CHANGES), default=0)
        out: list[str] = []
        for a in self.actions:
            if a.action == "approve" and a.action_id > since and a.actor not in out:
                out.append(a.actor)
        return out


@dataclass
class QueueItem:
    document_id: str
    source_uri: str
    doc_type: str | None
    status: str
    project_id: str | None
    contract_id: str | None
    co_id: str | None
    review_stage: str | None
    reasons: list[str]
    in_review_since: object
    corrections: int = 0
    approvals: int = 0


class Tx(Protocol):
    """What the service needs from a store, inside one transaction."""
    def load(self, document_id: str) -> DocState | None: ...
    def ledger(self) -> Ledger: ...
    def known_projects(self) -> dict[str, str]: ...
    def contract_project(self, contract_id: str) -> str | None: ...
    def add_action(self, document_id: str, actor: str, role: str, action: str, target: str | None,
                   old_value, new_value, note: str | None) -> int: ...
    def put_correction(self, document_id: str, path: str, model_value, value, actor: str, action_id: int) -> None: ...
    def set_match(self, document_id: str, project_id: str, contract_id: str | None, co_id: str | None,
                  status: str) -> None: ...
    def set_status(self, document_id: str, status: str) -> None: ...
    def publish(self, state: DocState, res: ExtractResult, output: dict, reviewers: list[str]) -> None: ...
    def waiting_on(self, contract_id: str, exclude: str) -> list[tuple[str, str]]: ...


class Store(Protocol):
    def queue(self) -> list[QueueItem]: ...
    def tx(self, lock_document: str | None = None) -> AbstractContextManager[Tx]: ...


@dataclass
class ReviewView:
    state: DocState
    output: dict | None = None            # the corrected answer
    result: ExtractResult | None = None   # checks on it, as they stand now
    build_error: str | None = None
    flagged: set[str] = field(default_factory=set)
    second_review: list[str] = field(default_factory=list)
    approvals: list[str] = field(default_factory=list)
    projects: dict[str, str] = field(default_factory=dict)

    @property
    def version(self) -> str:
        return self.state.version

    @property
    def is_open(self) -> bool:
        return self.state.status in OPEN_STATUSES

    @property
    def checks_pass(self) -> bool:
        return self.result is not None and self.result.status == PUBLISHED

    @property
    def approvals_needed(self) -> int:
        return 2 if self.second_review else 1

    def blockers(self) -> list[str]:
        """Why the document can't be approved yet (empty when it can)."""
        s = self.state
        if not self.is_open:
            return [f"it is {s.status.replace('_', ' ')}, not waiting for review"]
        if s.project_id is None:
            return ["it has no project yet: choose one below"]
        if s.model_output is None:
            return ["its figures haven't been read yet: it goes back for extraction once it has a project "
                    "and contract"]
        if self.build_error:
            return [f"the answer can't be read: {self.build_error}"]
        if not self.checks_pass:
            return [f"{len(self.result.report.failed) if self.result and self.result.report else 'some'} "
                    "check(s) still fail"]
        return []


@dataclass
class Outcome:
    message: str
    published: bool = False
    waiting_on_this: list[tuple[str, str]] = field(default_factory=list)


class ReviewService:
    def __init__(self, store: Store, roles: RoleSource,
                 second_review_over: Decimal = DEFAULT_SECOND_REVIEW_OVER):
        self.store, self.roles, self.second_review_over = store, roles, Decimal(second_review_over)

    # -- access ---------------------------------------------------------------
    def require(self, user: str | None) -> str:
        if not is_reviewer(self.roles, user):
            raise Forbidden("The review queue is only open to the PM Controls Manager role.")
        return user

    # -- reading ----------------------------------------------------------------
    def queue(self, user: str | None) -> list[QueueItem]:
        self.require(user)
        return self.store.queue()

    def view(self, user: str | None, document_id: str) -> ReviewView:
        self.require(user)
        with self.store.tx() as tx:
            state = tx.load(document_id)
            if state is None:
                raise NotFound("No such document.")
            return self._view(tx, state)

    def _view(self, tx: Tx, state: DocState) -> ReviewView:
        v = ReviewView(state, projects=tx.known_projects(), approvals=state.approvals())
        if state.model_output is None or state.doc_type not in corr.FIELDS:
            return v
        try:
            v.output = corr.apply(state.model_output, state.doc_type, state.corrections)
        except corr.CorrectionError as exc:
            v.build_error = str(exc)
            return v
        v.second_review = corr.needs_second_review(state.doc_type, state.corrections, self.second_review_over)
        if state.project_id is None:
            return v
        try:
            extraction = build(state.doc_type, v.output)
        except SchemaError as exc:
            v.build_error = str(exc)
            return v
        ctx = MatchContext(state.project_id, state.contract_id, state.co_id, state.document_id)
        doc = ExtractInput(state.source_uri, state.sha256, state.doc_type, state.parsed, ctx)
        v.result = evaluate(ExtractResult(doc, extraction=extraction), tx.ledger())
        for c in v.result.report.failed if v.result.report else []:
            v.flagged |= corr.related_fields(state.doc_type, c.name, c.detail)
        return v

    # -- changes ----------------------------------------------------------------
    def _open(self, tx: Tx, document_id: str, version: str) -> DocState:
        state = tx.load(document_id)
        if state is None:
            raise NotFound("No such document.")
        if state.version != version:
            raise Conflict("Someone changed this document after you opened it. Nothing was saved; "
                           "the page now shows the latest version.")
        if state.status not in OPEN_STATUSES:
            raise ReviewError(f"This document is {state.status.replace('_', ' ')}, not waiting for review.")
        return state

    def save_corrections(self, user: str | None, document_id: str, version: str,
                         changes: dict[str, object], note: str | None = None) -> Outcome:
        """changes: path -> {value, page, quote} for a field, cell text for a
        table cell. Values equal to the current ones are ignored."""
        user = self.require(user)
        with self.store.tx(lock_document=document_id) as tx:
            state = self._open(tx, document_id, version)
            if state.model_output is None:
                raise ReviewError("There are no extracted figures to correct yet.")
            current = corr.apply(state.model_output, state.doc_type, state.corrections)
            saved = []
            for path, new in changes.items():
                name, row, _ = corr.check_path(state.doc_type, path)
                old = corr.get(current, state.doc_type, path)
                if row is None:
                    old, new = _clean_field(old, strict=False), _clean_field(new, strict=False)
                    if new == old:
                        continue
                    new = _clean_field(new)
                    if new["value"] != old["value"] and new["quote"] == old["quote"]:
                        new = corr.fix_quote(state.doc_type, name, new, state.parsed)
                else:
                    old, new = " ".join(old.split()), " ".join(str(new).split())
                if new == old:
                    continue
                model = corr.get(state.model_output, state.doc_type, path)
                action_id = tx.add_action(document_id, user, PM_CONTROLS_MANAGER, "correct", path, old, new, note)
                tx.put_correction(document_id, path, model, new, user, action_id)
                saved.append(path)
        if not saved:
            return Outcome("Nothing changed.")
        return Outcome(f"Saved {len(saved)} correction{'s' if len(saved) > 1 else ''} and re-ran the checks.")

    def approve(self, user: str | None, document_id: str, version: str, note: str | None = None) -> Outcome:
        user = self.require(user)
        with self.store.tx(lock_document=document_id) as tx:
            state = self._open(tx, document_id, version)
            view = self._view(tx, state)
            blockers = view.blockers()
            if blockers:
                raise ReviewError("It can't be approved yet: " + "; ".join(blockers) + ".")
            if user in view.approvals:
                raise ReviewError("You've already approved this version. A second PM Controls Manager has to "
                                  "approve it because a large amount was corrected.")
            tx.add_action(document_id, user, PM_CONTROLS_MANAGER, "approve", None, None,
                          {"checks": len(view.result.report.checks), "score": view.result.report.score}, note)
            approvals = view.approvals + [user]
            if len(approvals) < view.approvals_needed:
                return Outcome(
                    "Approved. A second PM Controls Manager needs to approve it too, because a corrected "
                    "amount is over $" + f"{self.second_review_over:,.0f} (" + ", ".join(view.second_review) + ").")
            tx.publish(state, view.result, view.output, approvals)
            tx.add_action(document_id, user, PM_CONTROLS_MANAGER, "publish", None, state.status, "published",
                          "approved by " + ", ".join(approvals))
            waiting = tx.waiting_on(state.contract_id, document_id) if (
                state.doc_type in ("subcontract", "work_order") and state.contract_id) else []
        return Outcome("Published. Its figures are now live for the PMs on " + (state.project_id or "") + ".",
                       True, waiting)

    def reject(self, user: str | None, document_id: str, version: str, note: str) -> Outcome:
        user = self.require(user)
        note = " ".join((note or "").split())
        if not note:
            raise ReviewError("Say why it's rejected, so the next person knows.")
        with self.store.tx(lock_document=document_id) as tx:
            state = self._open(tx, document_id, version)
            tx.add_action(document_id, user, PM_CONTROLS_MANAGER, "reject", "status", state.status, "rejected", note)
            tx.set_status(document_id, "rejected")
        return Outcome("Rejected. It stays out of the chatbot, and the pipeline won't pick it up again.")

    def reassign(self, user: str | None, document_id: str, version: str, project_id: str,
                 contract_id: str | None = None, co_id: str | None = None, note: str | None = None) -> Outcome:
        user = self.require(user)
        project_id = (project_id or "").strip()
        contract_id = (contract_id or "").strip().upper() or None
        co_id = (co_id or "").strip().upper() or None
        with self.store.tx(lock_document=document_id) as tx:
            state = self._open(tx, document_id, version)
            if project_id not in tx.known_projects():
                raise ReviewError(f"{project_id or 'No project'} is not a known project.")
            doc_type = state.doc_type
            if doc_type == "project_summary":
                contract_id = co_id = None
            elif doc_type in ("subcontract", "work_order"):
                co_id = None
                if not contract_id or DEFAULT_IDS.find("contract", contract_id) != [contract_id]:
                    raise ReviewError("Give the contract number, e.g. SC-2401-01.")
                owner = tx.contract_project(contract_id)
                if owner is not None and owner != project_id:
                    raise ReviewError(f"{contract_id} belongs to {owner}, not {project_id}.")
            elif doc_type == "change_order":
                if not contract_id or DEFAULT_IDS.find("contract", contract_id) != [contract_id]:
                    raise ReviewError("Give the contract this change order modifies, e.g. SC-2401-01.")
                if not co_id or DEFAULT_IDS.find("change_order", co_id) != [co_id]:
                    raise ReviewError("Give the change order number, e.g. CO-2401-003.")
                owner = tx.contract_project(contract_id)
                if owner is None:
                    raise ReviewError(f"{contract_id} isn't on file yet. Review or load its contract first.")
                if owner != project_id:
                    raise ReviewError(f"{contract_id} belongs to {owner}, not {project_id}.")
            else:
                raise ReviewError("Only project summaries, contracts and change orders can be published. "
                                  "Reject this file instead.")
            old = {"project_id": state.project_id, "contract_id": state.contract_id, "co_id": state.co_id}
            new = {"project_id": project_id, "contract_id": contract_id, "co_id": co_id}
            if old == new and state.match_method == "reviewer":
                return Outcome("Nothing changed.")
            # With figures already read, the checks re-run here against the new
            # match; without, the pipeline reads it next and publishes it only
            # if every check passes (or sends it back here).
            status = "in_review" if state.model_output is not None else "matched"
            tx.add_action(document_id, user, PM_CONTROLS_MANAGER, "reassign", "match", old, new, note)
            tx.set_match(document_id, project_id, contract_id, co_id, status)
        if status == "matched":
            return Outcome(f"Matched to {project_id}. It goes back to the pipeline to have its figures read; "
                           "it's published only if every check passes, and comes back here otherwise.")
        return Outcome(f"Matched to {project_id} and re-ran the checks.")


def _clean_field(new, strict: bool = True) -> dict:
    if not isinstance(new, dict):
        raise ReviewError("A field correction needs a value, a page and a quote.")
    try:
        page = int(str(new.get("page") or 0).strip() or 0)
    except ValueError:
        raise ReviewError("The page must be a number.") from None
    value = " ".join(str(new.get("value") or "").split())
    quote = " ".join(str(new.get("quote") or "").split())
    if strict and value and not 1 <= page <= 9999:
        raise ReviewError("A value needs the page it is printed on.")
    if not value:
        page, quote = 0, ""
    return {"value": value, "page": page, "quote": quote}
