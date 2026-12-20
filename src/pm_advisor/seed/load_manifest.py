"""Load the sample ground truth (manifest.json) straight into the schema.

Step 1 of the build plan loads the known-correct figures directly, without
any extraction, so the schema, views and access rules can be tested before
the pipeline exists. Each sample PDF becomes a published documents row keyed
by its real SHA-256, with match_method 'ground_truth'.

Runs as the pipeline role. Safe to run twice: every insert is an upsert keyed
by business IDs, and the documents table is keyed by file hash.

Usage:
    pm-advisor-seed --dsn "postgresql://pipeline@host/pm_advisor" --sample-dir testdata/sample-pdfs
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import psycopg

DEFAULT_SAMPLE_DIR = Path(__file__).resolve().parents[3] / "testdata" / "sample-pdfs"

DOC_TYPE_BY_LAYOUT = {"A": "subcontract", "B": "work_order"}


@dataclass
class LoadReport:
    counts: dict[str, int] = field(default_factory=dict)

    def add(self, table: str, n: int = 1) -> None:
        self.counts[table] = self.counts.get(table, 0) + n


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def load_manifest(sample_dir: Path = DEFAULT_SAMPLE_DIR) -> dict:
    with (sample_dir / "manifest.json").open() as f:
        return json.load(f)


def load_access_csv(sample_dir: Path = DEFAULT_SAMPLE_DIR) -> dict[str, list[str]]:
    """pm_access.csv as {user_id: [project_id, ...]}."""
    access: dict[str, list[str]] = {}
    with (sample_dir / "manifest-csv" / "pm_access.csv").open(newline="") as f:
        for row in csv.DictReader(f):
            access.setdefault(row["user_id"], []).append(row["project_number"])
    return {user: sorted(projects) for user, projects in access.items()}


def _document(conn, report, sample_dir, rel_path, *, project_id, doc_type,
              layout_variant=None, contract_id=None, co_id=None) -> str:
    path = sample_dir / rel_path
    if not path.is_file():
        raise FileNotFoundError(f"sample PDF missing: {path}")
    row = conn.execute(
        """
        INSERT INTO pm.documents (sha256, source_uri, size_bytes, doc_type, layout_variant,
                                  project_id, contract_id, co_id, status, match_method, confidence)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'published', 'ground_truth', 1)
        ON CONFLICT (sha256) DO UPDATE SET
          source_uri = EXCLUDED.source_uri, doc_type = EXCLUDED.doc_type,
          layout_variant = EXCLUDED.layout_variant, project_id = EXCLUDED.project_id,
          contract_id = EXCLUDED.contract_id, co_id = EXCLUDED.co_id,
          status = 'published', updated_at = now()
        RETURNING document_id
        """,
        (_sha256(path), rel_path, path.stat().st_size, doc_type, layout_variant,
         project_id, contract_id, co_id),
    ).fetchone()
    report.add("documents")
    return str(row[0])


def seed(conn: psycopg.Connection, sample_dir: Path = DEFAULT_SAMPLE_DIR) -> LoadReport:
    """Load every project, contract and change order from the manifest."""
    manifest = load_manifest(sample_dir)
    report = LoadReport()
    with conn.transaction():
        for p in manifest["projects"]:
            pid = p["project_number"]
            conn.execute(
                """
                INSERT INTO pm.projects (project_id, name, location, owner, owner_rep, pm_id, pm_name,
                  superintendent, budget, start_date, substantial_completion, delivery_method,
                  building_type, description)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (project_id) DO UPDATE SET
                  name = EXCLUDED.name, location = EXCLUDED.location, owner = EXCLUDED.owner,
                  owner_rep = EXCLUDED.owner_rep, pm_id = EXCLUDED.pm_id, pm_name = EXCLUDED.pm_name,
                  superintendent = EXCLUDED.superintendent, budget = EXCLUDED.budget,
                  start_date = EXCLUDED.start_date, substantial_completion = EXCLUDED.substantial_completion,
                  delivery_method = EXCLUDED.delivery_method, building_type = EXCLUDED.building_type,
                  description = EXCLUDED.description, updated_at = now()
                """,
                (pid, p["name"], p["location"], p["owner"], p.get("owner_rep"), p["pm_id"],
                 p.get("pm_name"), p.get("superintendent"), p["budget"], p["start_date"],
                 p["substantial_completion"], p.get("delivery_method"), p.get("building_type"),
                 p.get("description")),
            )
            report.add("projects")
            doc_id = _document(conn, report, sample_dir, p["file"], project_id=pid,
                               doc_type="project_summary")
            conn.execute("UPDATE pm.projects SET document_id = %s WHERE project_id = %s", (doc_id, pid))

            for seq, m in enumerate(p.get("milestones", []), start=1):
                conn.execute(
                    """
                    INSERT INTO pm.project_milestones (project_id, seq, name, milestone_date, document_id)
                    VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT (project_id, seq) DO UPDATE SET name = EXCLUDED.name,
                      milestone_date = EXCLUDED.milestone_date, document_id = EXCLUDED.document_id
                    """,
                    (pid, seq, m["name"], m["date"], doc_id),
                )
                report.add("project_milestones")
            for line_no, b in enumerate(p.get("budget_lines", []), start=1):
                conn.execute(
                    """
                    INSERT INTO pm.budget_lines (project_id, line_no, cost_code, description, budget, committed, document_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (project_id, line_no) DO UPDATE SET cost_code = EXCLUDED.cost_code,
                      description = EXCLUDED.description, budget = EXCLUDED.budget,
                      committed = EXCLUDED.committed, document_id = EXCLUDED.document_id
                    """,
                    (pid, line_no, b.get("cost_code"), b["description"], b.get("budget"),
                     b.get("committed"), doc_id),
                )
                report.add("budget_lines")

            for c in p["contracts"]:
                _seed_contract(conn, report, sample_dir, pid, c)
    return report


def _seed_contract(conn, report, sample_dir, pid, c) -> None:
    v = c["vendor"]
    conn.execute(
        """
        INSERT INTO pm.vendors AS v (vendor_id, canonical_name, aliases, address, contact, phone, email, license)
        VALUES (%s,%s,ARRAY[%s]::text[],%s,%s,%s,%s,%s)
        ON CONFLICT (vendor_id) DO UPDATE SET
          aliases = (SELECT array_agg(DISTINCT a ORDER BY a)
                     FROM unnest(v.aliases || EXCLUDED.aliases) AS a),
          updated_at = now()
        """,
        (v["vendor_id"], v["name"], v["name"], v.get("address"), v.get("contact"),
         v.get("phone"), v.get("email"), v.get("license")),
    )
    report.add("vendors")

    cid = c["contract_number"]
    doc_id = _document(conn, report, sample_dir, c["file"], project_id=pid, contract_id=cid,
                       doc_type=DOC_TYPE_BY_LAYOUT[c["layout"]], layout_variant=c["layout"])
    conn.execute(
        """
        INSERT INTO pm.contracts (contract_id, project_id, vendor_id, layout, scope, contract_value,
          executed, start_date, completion, payment_terms, retainage_pct, ld_per_day, notice_days,
          warranty_months, document_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (contract_id) DO UPDATE SET
          project_id = EXCLUDED.project_id, vendor_id = EXCLUDED.vendor_id, layout = EXCLUDED.layout,
          scope = EXCLUDED.scope, contract_value = EXCLUDED.contract_value, executed = EXCLUDED.executed,
          start_date = EXCLUDED.start_date, completion = EXCLUDED.completion,
          payment_terms = EXCLUDED.payment_terms, retainage_pct = EXCLUDED.retainage_pct,
          ld_per_day = EXCLUDED.ld_per_day, notice_days = EXCLUDED.notice_days,
          warranty_months = EXCLUDED.warranty_months, document_id = EXCLUDED.document_id,
          updated_at = now()
        """,
        (cid, pid, v["vendor_id"], c["layout"], c.get("scope"), c["contract_value"], c.get("executed"),
         c.get("start"), c.get("completion"), c.get("payment_terms"), c.get("retainage_pct"),
         c.get("ld_per_day"), c.get("notice_days"), c.get("warranty_months"), doc_id),
    )
    report.add("contracts")

    for s in c.get("schedule_of_values", []):
        conn.execute(
            """
            INSERT INTO pm.sov_lines (contract_id, project_id, item, description, quantity, unit,
              unit_price, amount, document_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (contract_id, item) DO UPDATE SET description = EXCLUDED.description,
              quantity = EXCLUDED.quantity, unit = EXCLUDED.unit, unit_price = EXCLUDED.unit_price,
              amount = EXCLUDED.amount, document_id = EXCLUDED.document_id
            """,
            (cid, pid, str(s["item"]), s["description"], s.get("quantity"), s.get("unit"),
             s.get("unit_price"), s["amount"], doc_id),
        )
        report.add("sov_lines")

    for co in c.get("change_orders", []):
        _seed_change_order(conn, report, sample_dir, pid, cid, co)


def _seed_change_order(conn, report, sample_dir, pid, cid, co) -> None:
    co_id = co["co_number"]
    doc_id = _document(conn, report, sample_dir, co["file"], project_id=pid, contract_id=cid,
                       co_id=co_id, doc_type="change_order")
    conn.execute(
        """
        INSERT INTO pm.change_orders (co_id, project_id, contract_id, issued, reason_category, title,
          description, amount, schedule_days, status, status_date, decided_by, rejection_reason,
          contract_value_prior, revised_contract_value, revised_completion, document_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (co_id) DO UPDATE SET
          project_id = EXCLUDED.project_id, contract_id = EXCLUDED.contract_id, issued = EXCLUDED.issued,
          reason_category = EXCLUDED.reason_category, title = EXCLUDED.title,
          description = EXCLUDED.description, amount = EXCLUDED.amount,
          schedule_days = EXCLUDED.schedule_days, status = EXCLUDED.status,
          status_date = EXCLUDED.status_date, decided_by = EXCLUDED.decided_by,
          rejection_reason = EXCLUDED.rejection_reason,
          contract_value_prior = EXCLUDED.contract_value_prior,
          revised_contract_value = EXCLUDED.revised_contract_value,
          revised_completion = EXCLUDED.revised_completion, document_id = EXCLUDED.document_id,
          updated_at = now()
        """,
        (co_id, pid, cid, co.get("issued"), co.get("reason_category"), co.get("title"),
         co.get("description"), co["amount"], co.get("schedule_days") or 0, co["status"],
         co.get("status_date"), co.get("decided_by"), co.get("rejection_reason"),
         co.get("contract_value_prior"), co.get("revised_contract_value"),
         co.get("revised_completion"), doc_id),
    )
    report.add("change_orders")

    for li in co.get("line_items", []):
        conn.execute(
            """
            INSERT INTO pm.co_line_items (co_id, project_id, item, description, quantity, unit,
              unit_price, amount, document_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (co_id, item) DO UPDATE SET description = EXCLUDED.description,
              quantity = EXCLUDED.quantity, unit = EXCLUDED.unit, unit_price = EXCLUDED.unit_price,
              amount = EXCLUDED.amount, document_id = EXCLUDED.document_id
            """,
            (co_id, pid, int(li["item"]), li["description"], li.get("quantity"), li.get("unit"),
             li.get("unit_price"), li["amount"], doc_id),
        )
        report.add("co_line_items")

    # Status history: Pending from the issue date, then the decision if any.
    events = [("Pending", co["issued"])]
    if co["status"] != "Pending":
        events.append((co["status"], co["status_date"]))
    for status, status_date in events:
        conn.execute(
            """
            INSERT INTO pm.co_status_events (co_id, project_id, status, status_date, document_id)
            VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (co_id, status, status_date) DO NOTHING
            """,
            (co_id, pid, status, status_date, doc_id),
        )
        report.add("co_status_events")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load the sample manifest into the database")
    parser.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_PIPELINE_DSN"))
    parser.add_argument("--sample-dir", type=Path, default=DEFAULT_SAMPLE_DIR)
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("give --dsn or set PM_ADVISOR_PIPELINE_DSN")
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        report = seed(conn, args.sample_dir)
    for table, n in sorted(report.counts.items()):
        print(f"{table:20s} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
