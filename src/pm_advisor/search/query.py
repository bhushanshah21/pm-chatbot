"""Clause search for the chatbot (step 6's search_clauses tool).

    with project_scope(conn, allowed) as scoped:
        hits = search(scoped, "notice of claim", embedder, k=5)

Runs as the chatbot role, inside a project scope: the database's row-level
security decides which chunks exist for the caller, and filters given here
can only narrow that. The question is embedded with the same model the
chunks were, and the database does the rest (api.search_chunks): vector and
keyword search with every filter applied inside both, merged by reciprocal
rank fusion.
"""

from __future__ import annotations

from dataclasses import dataclass

from pm_advisor.search.embed import Embedder, vector_literal

_COLUMNS = ("chunk_id", "document_id", "project_id", "contract_id", "co_id", "doc_type", "kind",
            "section_title", "page_start", "page_end", "context", "text", "source_uri", "vector_rank",
            "keyword_rank", "score", "method")


@dataclass
class Hit:
    chunk_id: int
    document_id: str
    project_id: str
    contract_id: str | None
    co_id: str | None
    doc_type: str
    kind: str
    section_title: str
    page_start: int
    page_end: int
    context: str
    text: str
    source_uri: str
    vector_rank: int | None
    keyword_rank: int | None
    score: float
    method: str

    @property
    def citation(self) -> str:
        doc = self.co_id or self.contract_id or self.project_id
        pages = f"page {self.page_start}" if self.page_start == self.page_end else \
            f"pages {self.page_start}-{self.page_end}"
        return f"{doc}, {pages}"


def search(conn, query: str, embedder: Embedder, k: int = 5, project_ids: list[str] | None = None,
           contract_ids: list[str] | None = None, doc_types: list[str] | None = None,
           method: str = "auto", exact_limit: int = 20000, keyword_only: bool = False) -> list[Hit]:
    vec = None
    if not keyword_only:
        vectors, _ = embedder.embed([query])
        vec = vector_literal(vectors[0])
    rows = conn.execute(
        """SELECT * FROM api.search_chunks(%s, %s::vector, %s, %s, %s, %s, %s, %s, %s)""",
        (query, vec, embedder.model, k, project_ids, contract_ids, doc_types, method, exact_limit)).fetchall()
    return [Hit(*(str(v) if name == "document_id" else v for name, v in zip(_COLUMNS, r))) for r in rows]


@dataclass
class Freshness:
    project_id: str
    last_published_at: object
    published_documents: int
    documents_waiting: int
    documents_in_progress: int


def freshness(conn) -> dict[str, Freshness]:
    rows = conn.execute("SELECT project_id, last_published_at, published_documents, documents_waiting, "
                        "documents_in_progress FROM api.project_freshness ORDER BY project_id").fetchall()
    return {r[0]: Freshness(*r) for r in rows}
