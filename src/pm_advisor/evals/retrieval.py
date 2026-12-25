"""Retrieval recall@5 on the written question set (design gate: 90%).

    score = score_retrieval(chatbot_conn, embedder, questions, access_map)

Each question is asked as its user, inside that user's project scope, the
way the chatbot will ask it. A question counts as found when one of the top
five chunks is from the expected document and holds the expected words
(whitespace ignored). Before scoring, every question's expected chunk must
exist in what that user can see; a question that can't be answered from the
index is reported, not quietly scored as a miss.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pm_advisor.db.session import project_scope
from pm_advisor.evals.scoring import GATES
from pm_advisor.search.embed import Embedder
from pm_advisor.search.query import Hit, search

DEFAULT_QUESTIONS = Path(__file__).resolve().parents[3] / "testdata" / "search" / "questions.json"
K = 5


@dataclass
class Question:
    id: str
    asker: str
    question: str
    doc: str
    contains: str


@dataclass
class Miss:
    question: Question
    got: list[str]                    # citations of what came back


@dataclass
class RetrievalScore:
    total: int = 0
    found: int = 0
    misses: list[Miss] = field(default_factory=list)
    unanswerable: list[str] = field(default_factory=list)   # ids with no expected chunk in the index
    methods: dict[str, int] = field(default_factory=dict)

    @property
    def recall(self) -> float:
        return 0.0 if self.total == 0 else self.found / self.total

    @property
    def passed(self) -> bool:
        return not self.unanswerable and self.recall >= GATES["retrieval_recall_at_5"]

    def lines(self) -> list[str]:
        out = [f"retrieval recall@{K}: {self.found}/{self.total} = {self.recall:.1%} "
               f"(gate {GATES['retrieval_recall_at_5']:.0%}) {'PASS' if self.passed else 'FAIL'}"]
        for qid in self.unanswerable:
            out.append(f"  NOT IN INDEX {qid}")
        for m in self.misses:
            out.append(f"  MISS {m.question.id} {m.question.question!r} wanted {m.question.doc} "
                       f"[{m.question.contains}], got {', '.join(m.got)}")
        return out


def load_questions(path: Path = DEFAULT_QUESTIONS) -> list[Question]:
    data = json.loads(Path(path).read_text())
    return [Question(**{k: q[k] for k in ("id", "asker", "question", "doc", "contains")})
            for q in data["questions"]]


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def doc_number(project_id: str, contract_id: str | None, co_id: str | None, doc_type: str) -> str:
    if doc_type == "change_order":
        return co_id or ""
    if doc_type in ("subcontract", "work_order"):
        return contract_id or ""
    return project_id


def is_answer(hit: Hit, q: Question) -> bool:
    return (doc_number(hit.project_id, hit.contract_id, hit.co_id, hit.doc_type) == q.doc
            and _squash(q.contains) in _squash(hit.text))


def _has_answer_chunk(conn, q: Question, model: str) -> bool:
    rows = conn.execute(
        "SELECT project_id, contract_id, co_id, doc_type, text FROM api.chunks WHERE embedding_model = %s",
        (model,)).fetchall()
    want = _squash(q.contains)
    return any(doc_number(p, c, co, t) == q.doc and want in _squash(text) for p, c, co, t, text in rows)


def score_retrieval(conn, embedder: Embedder, questions: list[Question],
                    access_map: dict[str, set[str]], k: int = K) -> RetrievalScore:
    score = RetrievalScore()
    for q in questions:
        allowed = sorted(access_map.get(q.asker, set()))
        with project_scope(conn, allowed) as scoped:
            if not _has_answer_chunk(scoped, q, embedder.model):
                score.unanswerable.append(q.id)
                continue
            hits = search(scoped, q.question, embedder, k=k)
        score.total += 1
        for h in hits:
            score.methods[h.method] = score.methods.get(h.method, 0) + 1
        if any(is_answer(h, q) for h in hits):
            score.found += 1
        else:
            score.misses.append(Miss(q, [f"{h.citation} {h.section_title[:30]}" for h in hits]))
    return score
