"""Stage 8, publish: write checked extractions to the step 1 schema.

    results, ledger = extract_into_db(conn, folder, extractor, projects_csv)

For each file step 2 matched:
  * field_extract run: the model's raw JSON, prompt version, model and cost.
    A rerun with the same prompt version and model reuses it instead of
    calling the model again.
  * validate run: every check, the score and the reasons.
  * when every check passed, in one transaction: the business rows (vendor,
    contract and schedule of values; change order, its line items and its
    status history; project, milestones and budget lines), one
    field_provenance row per value (page and quoted span), the publish run,
    and the document's status set to published. Otherwise the document goes
    to review and nothing from it is written outside the pipeline tables.

Rows are keyed by business IDs and document_id, so a rerun rewrites the same
rows and adds none. A document already published is never extracted again;
a newer file for the same contract or change order is caught by step 2 (a
duplicate goes to review) and by the "not already published from another
file" check.

Runs as the pipeline role.
"""

from __future__ import annotations

import json
from pathlib import Path

from pm_advisor.extract import checks as checks_mod
from pm_advisor.extract.checks import MatchContext
from pm_advisor.extract.client import ExtractionResponse, Extractor
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.pipeline import (
    PUBLISHED, STAGE, STAGE_VERSION_BASE, ExtractInput, ExtractResult, run_extraction,
)
from pm_advisor.extract.prompts import PROMPT_VERSION
from pm_advisor.ingest.store import ingest_into_db
from pm_advisor.ingest.textlayer import Page, ParsedDocument, Row, Table

PUBLISH_STAGE, PUBLISH_VERSION = "publish", "publish/1"


def stage_version() -> str:
    return f"{STAGE_VERSION_BASE}:{PROMPT_VERSION}"


def parsed_from_json(sha256: str, out: dict) -> ParsedDocument:
    """A document's pages and tables as the text_layout stage recorded them."""
    pages = [Page(number=p["page"], text=p["text"], footer=p.get("footer", []), chars=p["chars"])
             for p in out["pages"]]
    tables = [Table(header=t["header"], rows=[Row(r["page"], r["cells"]) for r in t["rows"]], pages=t["pages"])
              for t in out["tables"]]
    return ParsedDocument(path=Path(""), sha256=sha256, size_bytes=0, pages=pages, tables=tables)


def _json(value):
    return None if value is None else json.loads(json.dumps(value, default=str))


def _add_run(conn, document_id, stage, version, input_key, outcome, output, error=None,
             prompt_version=None, model=None, cost=None) -> int | None:
    """Insert a stage run unless the latest one for the same inputs says the
    same thing. Returns the run_id (new or existing)."""
    output = _json(output)
    last = conn.execute(
        """SELECT run_id, outcome, output, error FROM pm.ingest_runs
           WHERE document_id = %s AND stage = %s AND stage_version = %s AND input_key = %s
           ORDER BY run_id DESC LIMIT 1""", (document_id, stage, version, input_key)).fetchone()
    if last is not None and (last[1], last[2], last[3]) == (outcome, output, error):
        return last[0]
    row = conn.execute(
        """INSERT INTO pm.ingest_runs (document_id, stage, stage_version, input_key, prompt_version, model,
                                       finished_at, outcome, error, output, cost_usd)
           VALUES (%s, %s, %s, %s, %s, %s, now(), %s, %s, %s::jsonb, %s)
           ON CONFLICT (document_id, stage, stage_version, input_key) WHERE outcome = 'succeeded'
           DO NOTHING RETURNING run_id""",
        (document_id, stage, version, input_key, prompt_version, model, outcome, error,
         None if output is None else json.dumps(output), cost)).fetchone()
    if row is not None:
        return row[0]
    return conn.execute(
        """SELECT run_id FROM pm.ingest_runs WHERE document_id = %s AND stage = %s AND stage_version = %s
           AND input_key = %s AND outcome = 'succeeded'""", (document_id, stage, version, input_key)).fetchone()[0]


class DbCachedExtractor:
    """Reuse a stored field_extract answer for the same document, prompt
    version and model; call the wrapped extractor otherwise."""

    def __init__(self, conn, inner: Extractor, doc_ids: dict[str, str]):
        self.conn, self.inner, self.doc_ids = conn, inner, doc_ids
        self.model = getattr(inner, "model", "unknown")

    def extract(self, doc_type, pages, sha256) -> ExtractionResponse:
        row = self.conn.execute(
            """SELECT output FROM pm.ingest_runs WHERE document_id = %s AND stage = %s
               AND stage_version = %s AND input_key = %s AND outcome = 'succeeded'
               ORDER BY run_id DESC LIMIT 1""",
            (self.doc_ids[sha256], STAGE, stage_version(), self.model)).fetchone()
        if row is not None:
            out = row[0]
            return ExtractionResponse(out["output"], out["model"], out["prompt_version"], "stored",
                                      out.get("usage") or {}, out.get("stop_reason"), out.get("request_hash"))
        return self.inner.extract(doc_type, pages, sha256)


# -- business rows ------------------------------------------------------------

def _upsert(conn, table: str, row: dict, key: tuple[str, ...]) -> None:
    cols = list(row)
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in key)
    conn.execute(
        f"""INSERT INTO pm.{table} ({", ".join(cols)}) VALUES ({", ".join(["%s"] * len(cols))})
            ON CONFLICT ({", ".join(key)}) DO UPDATE SET {updates}""",
        [row[c] for c in cols])


def _write_rows(conn, res: ExtractResult, document_id: str, run_id: int) -> None:
    rec = res.records
    if rec.project:
        p = dict(rec.project, document_id=document_id)
        _upsert(conn, "projects", p, ("project_id",))
        pid = p["project_id"]
        for m in rec.milestones:
            _upsert(conn, "project_milestones",
                    {"project_id": pid, "seq": m["seq"], "name": m["name"], "milestone_date": m["milestone_date"],
                     "document_id": document_id}, ("project_id", "seq"))
        conn.execute("DELETE FROM pm.project_milestones WHERE project_id = %s AND seq > %s",
                     (pid, len(rec.milestones)))
        for b in rec.budget_lines:
            _upsert(conn, "budget_lines",
                    {"project_id": pid, "line_no": b["line_no"], "cost_code": b["cost_code"],
                     "description": b["description"], "budget": b["budget"], "committed": b["committed"],
                     "document_id": document_id}, ("project_id", "line_no"))
        conn.execute("DELETE FROM pm.budget_lines WHERE project_id = %s AND line_no > %s",
                     (pid, len(rec.budget_lines)))

    if rec.contract:
        v = rec.vendor
        conn.execute(
            """INSERT INTO pm.vendors AS v (vendor_id, canonical_name, aliases, address, contact, phone,
                                            email, license)
               VALUES (%s, %s, ARRAY[%s]::text[], %s, %s, %s, %s, %s)
               ON CONFLICT (vendor_id) DO UPDATE SET
                 aliases = (SELECT array_agg(DISTINCT a ORDER BY a) FROM unnest(v.aliases || EXCLUDED.aliases) a),
                 address = coalesce(v.address, EXCLUDED.address), contact = coalesce(v.contact, EXCLUDED.contact),
                 phone = coalesce(v.phone, EXCLUDED.phone), email = coalesce(v.email, EXCLUDED.email),
                 license = coalesce(v.license, EXCLUDED.license), updated_at = now()""",
            (v["vendor_id"], v["canonical_name"], v["alias"], v["address"], v["contact"], v["phone"],
             v["email"], v["license"]))
        c = dict(rec.contract, document_id=document_id)
        _upsert(conn, "contracts", c, ("contract_id",))
        for ln in rec.sov_lines:
            _upsert(conn, "sov_lines",
                    {"contract_id": c["contract_id"], "project_id": c["project_id"], "item": ln["item"],
                     "description": ln["description"], "quantity": ln["quantity"], "unit": ln["unit"],
                     "unit_price": ln["unit_price"], "amount": ln["amount"], "document_id": document_id},
                    ("contract_id", "item"))
        conn.execute("DELETE FROM pm.sov_lines WHERE contract_id = %s AND NOT (item = ANY(%s))",
                     (c["contract_id"], [ln["item"] for ln in rec.sov_lines]))

    if rec.change_order:
        co = dict(rec.change_order, document_id=document_id)
        _upsert(conn, "change_orders", co, ("co_id",))
        for ln in rec.co_line_items:
            _upsert(conn, "co_line_items",
                    {"co_id": co["co_id"], "project_id": co["project_id"], "item": ln["item"],
                     "description": ln["description"], "quantity": ln["quantity"], "unit": ln["unit"],
                     "unit_price": ln["unit_price"], "amount": ln["amount"], "document_id": document_id},
                    ("co_id", "item"))
        conn.execute("DELETE FROM pm.co_line_items WHERE co_id = %s AND NOT (item = ANY(%s))",
                     (co["co_id"], [ln["item"] for ln in rec.co_line_items]))
        for status, status_date in rec.status_events:
            conn.execute(
                """INSERT INTO pm.co_status_events (co_id, project_id, status, status_date, document_id)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT (co_id, status, status_date) DO NOTHING""",
                (co["co_id"], co["project_id"], status, status_date, document_id))

    project_id = res.doc.ctx.project_id
    for pv in rec.provenance:
        conn.execute(
            """INSERT INTO pm.field_provenance (project_id, table_name, row_key, column_name, document_id, page,
                                                quoted_span, confidence, run_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (table_name, row_key, column_name, document_id) DO UPDATE SET
                 page = EXCLUDED.page, quoted_span = EXCLUDED.quoted_span,
                 confidence = EXCLUDED.confidence, run_id = EXCLUDED.run_id""",
            (project_id, pv.table_name, pv.row_key, pv.column_name, document_id, pv.page or None,
             pv.quoted_span, res.report.score, run_id))


def record(conn, res: ExtractResult, document_id: str) -> None:
    """Write one document's extract and validate runs, and its rows when it passed."""
    with conn.transaction():
        resp = res.response
        if resp is None:
            run_id = _add_run(conn, document_id, STAGE, stage_version(), res.input_key, "review",
                              {"document_status": res.status, "document_reasons": res.reasons}, res.error,
                              PROMPT_VERSION)
        else:
            run_id = _add_run(conn, document_id, STAGE, stage_version(), res.input_key, "succeeded", resp.to_json(), None, resp.prompt_version, resp.model, resp.cost_usd)
            if res.extraction is None:      # the answer didn't fit the schema
                _add_run(conn, document_id, checks_mod.STAGE, checks_mod.STAGE_VERSION, PROMPT_VERSION,
                         "review", {"document_status": res.status, "document_reasons": res.reasons}, res.error)
        if res.report is not None:
            _add_run(conn, document_id, checks_mod.STAGE, checks_mod.STAGE_VERSION, PROMPT_VERSION,
                     "succeeded" if res.status == PUBLISHED else "review", res.validate_json())
        if res.status == PUBLISHED:
            _write_rows(conn, res, document_id, run_id)
            _add_run(conn, document_id, PUBLISH_STAGE, PUBLISH_VERSION, PROMPT_VERSION, "succeeded",
                     {"rows": _row_counts(res)})
        conn.execute(
            "UPDATE pm.documents SET status = %s, confidence = %s, updated_at = now() WHERE document_id = %s",
            (res.status, res.report.score if res.report else 0, document_id))


def _row_counts(res: ExtractResult) -> dict:
    r = res.records
    return {k: v for k, v in {
        "projects": int(bool(r.project)), "project_milestones": len(r.milestones),
        "budget_lines": len(r.budget_lines), "contracts": int(bool(r.contract)), "sov_lines": len(r.sov_lines),
        "change_orders": int(bool(r.change_order)), "co_line_items": len(r.co_line_items),
        "co_status_events": len(r.status_events), "field_provenance": len(r.provenance)}.items() if v}


def matched_inputs(conn, parsed_by_sha: dict | None = None) -> list[ExtractInput]:
    """Every document step 2 matched and stage 8 hasn't published yet."""
    parsed_by_sha = parsed_by_sha or {}
    rows = conn.execute(
        """SELECT d.document_id::text, d.sha256, d.source_uri, d.doc_type, d.project_id, d.contract_id, d.co_id,
                  (SELECT output FROM pm.ingest_runs r WHERE r.document_id = d.document_id
                     AND r.stage = 'text_layout' ORDER BY run_id DESC LIMIT 1)
           FROM pm.documents d WHERE d.status = 'matched' ORDER BY d.source_uri""").fetchall()
    out = []
    for doc_id, sha, uri, doc_type, pid, cid, co_id, text_out in rows:
        parsed = parsed_by_sha.get(sha) or parsed_from_json(sha, text_out)
        out.append(ExtractInput(uri, sha, doc_type, parsed, MatchContext(pid, cid, co_id, doc_id)))
    return out


def extract_into_db(conn, root: Path, extractor: Extractor, projects_csv: Path | None = None):
    """Step 2 on the folder, then stages 6 to 8 on everything matched."""
    step2, _ = ingest_into_db(conn, root, projects_csv)
    inputs = matched_inputs(conn, {r.sha256: r.parsed for r in step2 if r.parsed is not None})
    return extract_matched(conn, inputs, extractor)


def extract_matched(conn, inputs: list[ExtractInput], extractor: Extractor):
    doc_ids = {d.sha256: d.ctx.document_id for d in inputs}
    cached = DbCachedExtractor(conn, extractor, doc_ids)
    ledger = Ledger.from_db(conn)

    def publisher(res: ExtractResult) -> None:
        res.input_key = cached.model
        record(conn, res, res.doc.ctx.document_id)

    results = run_extraction(inputs, cached, ledger, publisher)
    return results, ledger
