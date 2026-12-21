"""Record stages 2 to 4 in the step 1 schema.

  * pm.documents: one row per file, keyed by SHA-256, with doc_type,
    layout_variant, project_id, contract_id, co_id, status, match_method and
    confidence. project_id is set only for matched and pending_link files.
  * pm.ingest_runs: one row per stage attempt (text_layout, classify, match)
    with the stage version and its output, including the reasons and
    candidate projects a reviewer needs.

Safe to rerun: a run whose outcome and output equal the latest one for the
same document, stage, version and inputs is not written again. Files that a
person has decided on, or that are already published, are left alone.

Runs as the pipeline role.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from pm_advisor.ingest import classify as classify_stage
from pm_advisor.ingest import matching as match_stage
from pm_advisor.ingest import textlayer
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.pipeline import QUARANTINED, DocumentResult, ingest_folder

# Statuses and methods that ingestion never overwrites.
SETTLED_STATUSES = ("published", "superseded", "out_of_scope", "rejected")
SETTLED_METHODS = ("reviewer", "ground_truth")

MATCH_OUTCOME = {"matched": "succeeded", "pending_link": "skipped", "in_review": "review"}


@dataclass
class RecordReport:
    written: dict[str, int] = field(default_factory=dict)    # status -> documents written
    kept: int = 0                                            # settled documents left alone
    runs: int = 0                                            # ingest_runs rows added

    def add(self, status: str) -> None:
        self.written[status] = self.written.get(status, 0) + 1


def register_projects(conn, catalog: Catalog) -> int:
    """Make sure every known project has a pm.projects row, so a matched
    document can point at it. Existing rows are not changed."""
    n = 0
    for p in catalog.projects.values():
        cur = conn.execute(
            """INSERT INTO pm.projects (project_id, name, location, owner) VALUES (%s, %s, %s, %s)
               ON CONFLICT (project_id) DO NOTHING""",
            (p.project_id, p.name, p.location, p.owner))
        n += cur.rowcount
    return n


def settled_hashes(conn) -> set[str]:
    """Files ingestion leaves alone: published or closed, matched by a person,
    or held by a reviewer who has started on them (step 4's review screen)."""
    return {r[0] for r in conn.execute(
        """SELECT sha256 FROM pm.documents d WHERE status = ANY(%s) OR match_method = ANY(%s)
           OR EXISTS (SELECT 1 FROM pm.review_actions a WHERE a.document_id = d.document_id)""",
        (list(SETTLED_STATUSES), list(SETTLED_METHODS)))}


def _held(conn, document_id) -> bool:
    return conn.execute("SELECT EXISTS (SELECT 1 FROM pm.review_actions WHERE document_id = %s)",
                        (document_id,)).fetchone()[0]


def _json(value) -> dict | None:
    # Round-trip so the comparison with what Postgres hands back is exact.
    return None if value is None else json.loads(json.dumps(value))


def _add_run(conn, report, document_id, stage, version, input_key, outcome, output, error=None) -> None:
    output = _json(output)
    last = conn.execute(
        """SELECT outcome, output, error FROM pm.ingest_runs
           WHERE document_id = %s AND stage = %s AND stage_version = %s AND input_key = %s
           ORDER BY run_id DESC LIMIT 1""",
        (document_id, stage, version, input_key)).fetchone()
    if last is not None and (last[0], last[1], last[2]) == (outcome, output, error):
        return
    cur = conn.execute(
        """INSERT INTO pm.ingest_runs (document_id, stage, stage_version, input_key, finished_at,
                                       outcome, error, output)
           VALUES (%s, %s, %s, %s, now(), %s, %s, %s::jsonb)
           ON CONFLICT (document_id, stage, stage_version, input_key) WHERE outcome = 'succeeded'
           DO NOTHING""",
        (document_id, stage, version, input_key, outcome, error,
         None if output is None else json.dumps(output)))
    report.runs += cur.rowcount


def record(conn, res: DocumentResult, report: RecordReport | None = None) -> str:
    """Write one file's result. Returns its document_id."""
    report = report or RecordReport()
    with conn.transaction():
        row = conn.execute(
            "SELECT document_id, status, match_method FROM pm.documents WHERE sha256 = %s FOR UPDATE",
            (res.sha256,)).fetchone()
        if row and (row[1] in SETTLED_STATUSES or row[2] in SETTLED_METHODS or _held(conn, row[0])):
            report.kept += 1
            return str(row[0])

        cls, m = res.classification, res.match
        values = dict(
            sha256=res.sha256, source_uri=res.rel_path, size_bytes=res.size_bytes,
            page_count=res.parsed.page_count if res.parsed else None,
            doc_type=cls.doc_type if cls else None,
            layout_variant=cls.layout_variant if cls else None,
            project_id=res.project_id, contract_id=res.contract_id, co_id=res.co_id,
            status=res.status, match_method=m.method if m else None,
            confidence=round(res.confidence, 3))
        cols = ", ".join(values)
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in values if c != "sha256")
        document_id = conn.execute(
            f"""INSERT INTO pm.documents ({cols}) VALUES ({", ".join(["%s"] * len(values))})
                ON CONFLICT (sha256) DO UPDATE SET {updates}, updated_at = now()
                RETURNING document_id""",
            list(values.values())).fetchone()[0]
        report.add(res.status)

        if res.status == QUARANTINED:
            _add_run(conn, report, document_id, textlayer.STAGE, textlayer.STAGE_VERSION, "",
                     "failed", None, res.error)
            return str(document_id)

        _add_run(conn, report, document_id, textlayer.STAGE, textlayer.STAGE_VERSION, "",
                 "review" if res.parsed.pages_without_text else "succeeded", res.parsed.to_json())
        _add_run(conn, report, document_id, classify_stage.STAGE, classify_stage.STAGE_VERSION,
                 res.rel_path, "review" if cls.needs_review else "succeeded",
                 {**cls.to_json(), "path": res.path.to_json()})
        output = {**m.to_json(), "document_status": res.status, "document_reasons": res.reasons}
        if res.status == "in_review":
            outcome, error = "review", None
        else:
            outcome = MATCH_OUTCOME[res.status]
            error = "; ".join(m.reasons) if res.status == "pending_link" else None
        _add_run(conn, report, document_id, match_stage.STAGE, match_stage.STAGE_VERSION,
                 res.rel_path, outcome, output, error)
        return str(document_id)


def ingest_into_db(conn, root: Path, projects_csv: Path | None = None) -> tuple[list[DocumentResult], RecordReport]:
    """Register known projects, then read, classify, match and record every
    PDF under root that is not already settled."""
    if projects_csv is not None:
        register_projects(conn, Catalog.from_projects_csv(projects_csv))
    catalog = Catalog.from_db(conn)
    results = ingest_folder(root, catalog, skip_sha256=settled_hashes(conn))
    report = RecordReport()
    for res in results:
        record(conn, res, report)
    return results, report
