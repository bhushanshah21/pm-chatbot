"""What runs after a file lands: stages 2 to 4, and 6 to 8 when an extractor
is given.

In Azure, landing puts {document_id, stage} on the text-layout queue and the
stage workers take it from there. IngestProcessor runs the same code in the
sync process, for tests, demos and small loads: it reads the landed copy
from the blob store, so it never depends on the SharePoint path existing on
disk, and records the result with step 2's store.
"""

from __future__ import annotations

from pm_advisor.ingest import classify as classify_stage
from pm_advisor.ingest import textlayer
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.paths import path_evidence
from pm_advisor.ingest.pipeline import QUARANTINED, DocumentResult, match_one
from pm_advisor.ingest.store import record


class IngestProcessor:
    """extractor: stages 6 to 8 for a matched document; embedder: stage 9
    (chunk and embed) once it is published. Without them the document stops
    at matched, for the stage workers to pick up."""

    def __init__(self, blobs, extractor=None, embedder=None):
        self.blobs, self.extractor, self.embedder = blobs, extractor, embedder

    def _read(self, sha256: str, source_uri: str, size: int | None, blob_uri: str | None) -> DocumentResult:
        res = DocumentResult(source_uri, sha256, size or 0, path_evidence(source_uri))
        try:
            with self.blobs.local_file(sha256, blob_uri) as path:
                res.size_bytes = path.stat().st_size
                res.parsed = textlayer.read_pdf(path)
        except Exception as exc:   # corrupt, encrypted, not a PDF, or the copy is missing
            res.status, res.error = QUARANTINED, f"{type(exc).__name__}: {exc}"
            res.reasons.append("the file could not be read as a PDF")
            return res
        if res.parsed.pages_without_text:
            res.reasons.append("no text layer on page " + ", ".join(map(str, res.parsed.pages_without_text)))
        res.classification = classify_stage.classify(res.parsed, res.path)
        if res.classification.needs_review:
            res.reasons.extend(res.classification.reasons or ["document type is uncertain"])
        return res

    def process(self, conn, document_id: str, release_sha: str | None = None) -> str:
        """Run the stages for one landed document. release_sha is the version
        it replaces: its claim on the contract or change order number is
        dropped for this match, so a new version isn't taken for a duplicate."""
        row = conn.execute(
            "SELECT sha256, source_uri, size_bytes, blob_uri FROM pm.documents WHERE document_id = %s",
            (document_id,)).fetchone()
        if row is None:
            return "missing"
        sha, source_uri, size, blob_uri = row
        res = self._read(sha, source_uri, size, blob_uri)
        catalog = Catalog.from_db(conn)
        catalog.release(sha)
        if release_sha:
            catalog.release(release_sha)
        match_one(res, catalog)
        record(conn, res)
        if res.status == "matched" and self.extractor is not None:
            from pm_advisor.extract.publish import extract_matched, matched_inputs
            inputs = [i for i in matched_inputs(conn, {sha: res.parsed}) if i.ctx.document_id == document_id]
            if inputs:
                extract_matched(conn, inputs, self.extractor)
        status = conn.execute("SELECT status FROM pm.documents WHERE document_id = %s", (document_id,)).fetchone()[0]
        if status == "published" and self.embedder is not None:
            from pm_advisor.search.index import index_published
            index_published(conn, self.embedder, [document_id])
        return status

    def retry_pending(self, conn) -> int:
        """Change orders that waited for their contract: match them again."""
        ids = [r[0] for r in conn.execute(
            "SELECT document_id::text FROM pm.documents WHERE status = 'pending_link' ORDER BY source_uri")]
        for doc_id in ids:
            self.process(conn, doc_id)
        return len(ids)
