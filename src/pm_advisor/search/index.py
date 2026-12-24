"""Stage 9, chunk and embed: write the search index for published documents.

    report = index_published(conn, embedder)

For every published document whose chunks were not yet made with this
chunker version and embedding model:
  * its page text and tables come from its text_layout run (stage 2);
  * the context line comes from the published rows: project name, vendor,
    and a change order's contract;
  * chunks are embedded, then written in one transaction that replaces the
    document's old chunks, together with a chunk_embed run holding the
    counts, the tokens and the cost.

A rerun with the same chunker and model does nothing (the chunk_embed run
is the record). A new chunker version or embedding model re-indexes every
document. Only published documents are indexed, so nothing unmatched or in
review can be searched; the api views also hide the chunks of a document
that stops being published (superseded, or sent back to review).

Runs as the pipeline role.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from pm_advisor.extract.publish import parsed_from_json
from pm_advisor.search.chunking import CHUNKER_VERSION, Chunk, Label, chunk_document
from pm_advisor.search.embed import DIMENSIONS, Embedder, Usage, vector_literal

STAGE = "chunk_embed"
STAGE_VERSION = f"chunk_embed/1:{CHUNKER_VERSION}"
EMBED_BATCH_DOCS = 20


def input_key(embedder: Embedder) -> str:
    return f"{embedder.model}:{DIMENSIONS}"


@dataclass
class IndexReport:
    documents: int = 0
    chunks: int = 0
    usage: Usage = field(default_factory=Usage)
    failed: list[tuple[str, str]] = field(default_factory=list)   # (source_uri, error)


@dataclass
class PendingDoc:
    document_id: str
    source_uri: str
    doc_type: str
    label: Label
    parsed: object

    @property
    def number(self) -> str:
        return self.label.doc_number


def _doc_number(row) -> str:
    _, _, uri, doc_type, project_id, contract_id, co_id = row[:7]
    if doc_type == "change_order" and co_id:
        return co_id
    if doc_type in ("subcontract", "work_order") and contract_id:
        return contract_id
    if doc_type == "project_summary":
        return project_id
    return Path(uri).stem


def pending_documents(conn, embedder: Embedder, document_ids: list[str] | None = None) -> list[PendingDoc]:
    """Published documents not yet indexed with this chunker and model."""
    rows = conn.execute(
        """SELECT d.document_id::text, d.sha256, d.source_uri, d.doc_type, d.project_id, d.contract_id, d.co_id,
                  p.name, v.canonical_name,
                  (SELECT output FROM pm.ingest_runs r WHERE r.document_id = d.document_id
                     AND r.stage = 'text_layout' AND r.outcome = 'succeeded' ORDER BY run_id DESC LIMIT 1)
           FROM pm.documents d
           LEFT JOIN pm.projects p ON p.project_id = d.project_id
           LEFT JOIN pm.contracts c ON c.contract_id = d.contract_id
           LEFT JOIN pm.vendors v ON v.vendor_id = c.vendor_id
           WHERE d.status = 'published'
             AND (%s::uuid[] IS NULL OR d.document_id = ANY (%s::uuid[]))
             AND NOT EXISTS (
               SELECT 1 FROM pm.ingest_runs r WHERE r.document_id = d.document_id AND r.stage = %s
                 AND r.stage_version = %s AND r.input_key = %s AND r.outcome = 'succeeded')
           ORDER BY d.source_uri""",
        (document_ids, document_ids, STAGE, STAGE_VERSION, input_key(embedder))).fetchall()
    out = []
    for row in rows:
        doc_id, sha, uri, doc_type, pid, cid, _co, pname, vendor, text_out = row
        if text_out is None:
            continue
        label = Label(doc_number=_doc_number(row), doc_type=doc_type, project_id=pid, project_name=pname,
                      vendor_name=vendor, contract_id=cid if doc_type == "change_order" else None)
        out.append(PendingDoc(doc_id, uri, doc_type, label, parsed_from_json(sha, text_out)))
    return out


def _write(conn, doc: PendingDoc, chunks: list[Chunk], vectors: list[list[float]], model: str,
           usage: Usage) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM pm.chunks WHERE document_id = %s", (doc.document_id,))
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO pm.chunks (document_id, project_id, doc_type, chunk_no, kind, section_title,
                                          page_start, page_end, context, text, token_estimate, embedding,
                                          embedding_model, stage_version)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s)""",
                [(doc.document_id, doc.label.project_id, doc.doc_type, c.chunk_no, c.kind, c.section_title,
                  c.page_start, c.page_end, c.context, c.text, c.token_estimate, vector_literal(v), model,
                  STAGE_VERSION) for c, v in zip(chunks, vectors)])
        conn.execute(
            """INSERT INTO pm.ingest_runs (document_id, stage, stage_version, input_key, model, finished_at,
                                           outcome, output, cost_usd)
               VALUES (%s, %s, %s, %s, %s, now(), 'succeeded', %s::jsonb, %s)
               ON CONFLICT (document_id, stage, stage_version, input_key) WHERE outcome = 'succeeded'
               DO NOTHING""",
            (doc.document_id, STAGE, STAGE_VERSION, f"{model}:{DIMENSIONS}", model,
             json.dumps({"chunks": len(chunks), "tables": sum(c.kind == "table" for c in chunks),
                         "token_estimate": sum(c.token_estimate for c in chunks), "tokens": usage.tokens}),
             round(usage.cost_usd, 6)))


def index_published(conn, embedder: Embedder, document_ids: list[str] | None = None) -> IndexReport:
    """Chunk and embed every published document that needs it."""
    report = IndexReport()
    docs = pending_documents(conn, embedder, document_ids)
    for i in range(0, len(docs), EMBED_BATCH_DOCS):
        batch = docs[i:i + EMBED_BATCH_DOCS]
        chunked = [(d, chunk_document(d.parsed, d.doc_type, d.label)) for d in batch]
        texts = [c.embed_text for _, cs in chunked for c in cs]
        try:
            vectors, usage = embedder.embed(texts)
        except Exception as exc:              # the service is down: record it, keep the rest of the run
            for d, _ in chunked:
                report.failed.append((d.source_uri, str(exc)))
                _record_failure(conn, d, embedder, str(exc))
            continue
        report.usage.tokens += usage.tokens
        report.usage.requests += usage.requests
        report.usage.retries += usage.retries
        pos = 0
        total_est = sum(c.token_estimate for _, cs in chunked for c in cs) or 1
        for d, cs in chunked:
            share = Usage(tokens=round(usage.tokens * sum(c.token_estimate for c in cs) / total_est))
            _write(conn, d, cs, vectors[pos:pos + len(cs)], embedder.model, share)
            pos += len(cs)
            report.documents += 1
            report.chunks += len(cs)
    return report


def _record_failure(conn, doc: PendingDoc, embedder: Embedder, error: str) -> None:
    conn.execute(
        """INSERT INTO pm.ingest_runs (document_id, stage, stage_version, input_key, model, finished_at,
                                       outcome, error)
           VALUES (%s, %s, %s, %s, %s, now(), 'failed', %s)""",
        (doc.document_id, STAGE, STAGE_VERSION, input_key(embedder), embedder.model, error[:2000]))
