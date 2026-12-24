"""The review store in Postgres. Runs as the review screen's login (pm_review).

Every call of the service is one transaction here. A change locks the
document's row first (SELECT ... FOR UPDATE), so two reviewers acting on the
same document are serialised, and the service's version check then refuses
the one that acted on an older page. Publishing reuses step 3's writer, so a
reviewed document produces exactly the rows, status history and provenance a
clean one does, plus a ground truth row with the published answer.
"""

from __future__ import annotations

import json
from contextlib import contextmanager

from psycopg.types.json import Jsonb

from pm_advisor.extract import checks as checks_mod
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.pipeline import ExtractResult
from pm_advisor.extract.publish import (
    PUBLISH_STAGE, PUBLISH_VERSION, STAGE, _add_run, _row_counts, _write_rows, parsed_from_json, stage_version,
)
from pm_advisor.review.corrections import Correction
from pm_advisor.review.service import Action, DocState, QueueItem

REVIEW_INPUT = "reviewer"


def _j(value):
    return Jsonb(json.loads(json.dumps(value, default=str)))


class PgReviewStore:
    def __init__(self, connect):
        """connect: a function returning a new psycopg connection (autocommit)."""
        self.connect = connect

    def queue(self) -> list[QueueItem]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT q.document_id::text, q.source_uri, q.doc_type, q.status, q.project_id, q.contract_id,
                          q.co_id, q.review_stage, q.reasons,
                          (SELECT min(r.started_at) FROM pm.ingest_runs r
                            WHERE r.document_id = q.document_id AND r.outcome IN ('review', 'skipped')),
                          (SELECT count(*) FROM pm.review_corrections c WHERE c.document_id = q.document_id),
                          (SELECT count(DISTINCT a.actor) FROM pm.review_actions a
                            WHERE a.document_id = q.document_id AND a.action = 'approve'
                              AND a.action_id > coalesce((SELECT max(b.action_id) FROM pm.review_actions b
                                                           WHERE b.document_id = q.document_id
                                                             AND b.action IN ('correct', 'reassign')), 0))
                   FROM pm.review_queue q""").fetchall()
        items = [QueueItem(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], list(r[8] or []), r[9] or None,
                           r[10], r[11]) for r in rows]
        return sorted(items, key=lambda q: (q.in_review_since is None, str(q.in_review_since), q.source_uri))

    @contextmanager
    def tx(self, lock_document: str | None = None):
        with self.connect() as conn:
            with conn.transaction():
                if lock_document is not None:
                    conn.execute("SELECT 1 FROM pm.documents WHERE document_id = %s FOR UPDATE", (lock_document,))
                yield _PgTx(conn)


class _PgTx:
    def __init__(self, conn):
        self.conn = conn

    def load(self, document_id: str) -> DocState | None:
        c = self.conn
        row = c.execute(
            """SELECT document_id::text, sha256, source_uri, doc_type, status, project_id, contract_id, co_id,
                      match_method, updated_at
               FROM pm.documents WHERE document_id = %s""", (document_id,)).fetchone()
        if row is None:
            return None
        state = DocState(*row)
        q = c.execute("SELECT review_stage, reasons, candidates FROM pm.review_queue WHERE document_id = %s",
                      (document_id,)).fetchone()
        if q is not None:
            state.review_stage, state.reasons, state.candidates = q[0], list(q[1] or []), list(q[2] or [])
        state.in_review_since = c.execute(
            "SELECT min(started_at) FROM pm.ingest_runs WHERE document_id = %s AND outcome IN ('review', 'skipped')",
            (document_id,)).fetchone()[0]
        out = c.execute(
            """SELECT output FROM pm.ingest_runs WHERE document_id = %s AND stage = %s AND stage_version = %s
               AND outcome = 'succeeded' ORDER BY run_id DESC LIMIT 1""",
            (document_id, STAGE, stage_version())).fetchone()
        if out is not None and isinstance(out[0], dict) and isinstance(out[0].get("output"), dict):
            state.model_output, state.model = out[0]["output"], out[0].get("model")
        text = c.execute(
            """SELECT output FROM pm.ingest_runs WHERE document_id = %s AND stage = 'text_layout'
               AND output IS NOT NULL ORDER BY run_id DESC LIMIT 1""", (document_id,)).fetchone()
        if text is not None:
            state.parsed = parsed_from_json(state.sha256, text[0])
        for path, model_value, value, by, at in c.execute(
                """SELECT path, model_value, value, corrected_by, corrected_at FROM pm.review_corrections
                   WHERE document_id = %s ORDER BY path""", (document_id,)):
            state.corrections[path] = Correction(path, value, model_value, by, at)
        state.actions = [Action(*a) for a in c.execute(
            """SELECT action_id, actor, actor_role, action, target, old_value, new_value, note, at
               FROM pm.review_actions WHERE document_id = %s ORDER BY action_id""", (document_id,))]
        return state

    def ledger(self) -> Ledger:
        return Ledger.from_db(self.conn)

    def known_projects(self) -> dict[str, str]:
        return dict(self.conn.execute("SELECT project_id, name FROM pm.projects ORDER BY project_id").fetchall())

    def contract_project(self, contract_id: str) -> str | None:
        row = self.conn.execute("SELECT project_id FROM pm.contracts WHERE contract_id = %s",
                                (contract_id,)).fetchone()
        if row is not None:
            return row[0]
        hits = self.conn.execute(
            """SELECT DISTINCT project_id FROM pm.documents WHERE contract_id = %s AND project_id IS NOT NULL
               AND doc_type IN ('subcontract', 'work_order')
               AND status NOT IN ('rejected', 'out_of_scope', 'superseded')""", (contract_id,)).fetchall()
        return hits[0][0] if len(hits) == 1 else None

    def add_action(self, document_id, actor, role, action, target, old_value, new_value, note) -> int:
        return self.conn.execute(
            """INSERT INTO pm.review_actions (document_id, actor, actor_role, action, target, old_value,
                                              new_value, note)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING action_id""",
            (document_id, actor, role, action, target, _j(old_value), _j(new_value), note)).fetchone()[0]

    def put_correction(self, document_id, path, model_value, value, actor, action_id) -> None:
        self.conn.execute(
            """INSERT INTO pm.review_corrections (document_id, path, model_value, value, corrected_by, action_id)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (document_id, path) DO UPDATE SET value = EXCLUDED.value,
                 corrected_by = EXCLUDED.corrected_by, corrected_at = clock_timestamp(),
                 action_id = EXCLUDED.action_id""",
            (document_id, path, _j(model_value), _j(value), actor, action_id))
        self._touch(document_id)

    def _touch(self, document_id) -> None:
        self.conn.execute("UPDATE pm.documents SET updated_at = clock_timestamp() WHERE document_id = %s",
                          (document_id,))

    def set_match(self, document_id, project_id, contract_id, co_id, status) -> None:
        self.conn.execute(
            """UPDATE pm.documents SET project_id = %s, contract_id = %s, co_id = %s, status = %s,
                      match_method = 'reviewer', confidence = 1, updated_at = clock_timestamp()
               WHERE document_id = %s""", (project_id, contract_id, co_id, status, document_id))

    def set_status(self, document_id, status) -> None:
        self.conn.execute("UPDATE pm.documents SET status = %s, updated_at = clock_timestamp() WHERE document_id = %s",
                          (status, document_id))

    def publish(self, state: DocState, res: ExtractResult, output: dict, reviewers: list[str]) -> None:
        c = self.conn
        run_id = _add_run(c, state.document_id, checks_mod.STAGE, checks_mod.STAGE_VERSION, REVIEW_INPUT,
                          "succeeded", {**res.validate_json(), "reviewed_by": reviewers,
                                        "corrected_paths": sorted(state.corrections), "answer": output})
        _write_rows(c, res, state.document_id, run_id)
        _add_run(c, state.document_id, PUBLISH_STAGE, PUBLISH_VERSION, REVIEW_INPUT, "succeeded",
                 {"rows": _row_counts(res), "reviewed_by": reviewers})
        c.execute("""UPDATE pm.documents SET status = 'published', confidence = %s, updated_at = clock_timestamp()
                     WHERE document_id = %s""", (res.report.score, state.document_id))
        c.execute(
            """INSERT INTO pm.ground_truth (document_id, sha256, source_uri, doc_type, output, corrected_paths,
                                            reviewed_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (document_id) DO UPDATE SET output = EXCLUDED.output,
                 corrected_paths = EXCLUDED.corrected_paths, reviewed_by = EXCLUDED.reviewed_by,
                 reviewed_at = clock_timestamp()""",
            (state.document_id, state.sha256, state.source_uri, state.doc_type, _j(output),
             sorted(state.corrections), reviewers))

    def waiting_on(self, contract_id: str, exclude: str) -> list[tuple[str, str]]:
        return [tuple(r) for r in self.conn.execute(
            """SELECT document_id::text, source_uri FROM pm.documents
               WHERE contract_id = %s AND document_id <> %s AND status IN ('in_review', 'pending_link')
               ORDER BY source_uri""", (contract_id, exclude)).fetchall()]


def export_ground_truth(conn, out_dir) -> int:
    """Write each reviewed document's published answer as a recorded answer
    (the format of testdata/extraction-fixtures), for the eval set."""
    from pathlib import Path
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for sha, uri, doc_type, output, paths, by in conn.execute(
            """SELECT sha256, source_uri, doc_type, output, corrected_paths, reviewed_by FROM pm.ground_truth
               ORDER BY source_uri"""):
        rec = {"sha256": sha, "doc_type": doc_type, "file": uri, "model": "reviewer", "source": "ground_truth",
               "corrected_paths": paths, "reviewed_by": by, "output": output}
        name = Path(uri).stem or sha
        (out / f"{name}.json").write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
        n += 1
    return n
