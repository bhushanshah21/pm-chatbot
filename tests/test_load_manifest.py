"""The sample ground truth loads cleanly and the derived views agree with it.

Data is loaded from manifest.json; the checks compare against the separate
flat files in manifest-csv/, so the two sources check each other.
"""

import csv
import hashlib
from decimal import Decimal

import psycopg
import pytest

from pm_advisor.db.session import project_scope
from pm_advisor.seed.load_manifest import seed

from .conftest import SAMPLE_DIR

ALL = ["PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2404", "PRJ-2405"]


def read_csv(name):
    with (SAMPLE_DIR / "manifest-csv" / name).open(newline="") as f:
        return list(csv.DictReader(f))


def money(s):
    return Decimal(s).quantize(Decimal("0.01"))


def counts(conn):
    tables = ["projects", "project_milestones", "budget_lines", "vendors", "contracts",
              "sov_lines", "change_orders", "co_line_items", "co_status_events", "documents"]
    return {t: conn.execute(f"SELECT count(*) FROM pm.{t}").fetchone()[0] for t in tables}


def test_row_counts_match_csv(pipeline_conn):
    c = counts(pipeline_conn)
    assert c["projects"] == len(read_csv("projects.csv")) == 5
    assert c["contracts"] == len(read_csv("contracts.csv")) == 19
    assert c["sov_lines"] == len(read_csv("sov_lines.csv")) == 172
    assert c["change_orders"] == len(read_csv("change_orders.csv")) == 15
    assert c["co_line_items"] == len(read_csv("co_line_items.csv")) == 35
    assert c["vendors"] == len({r["vendor_id"] for r in read_csv("contracts.csv")})
    assert c["documents"] == len(list(SAMPLE_DIR.rglob("*.pdf"))) == 39
    # One Pending event per CO plus one decision per approved or rejected CO.
    assert c["co_status_events"] == 15 + 12


def test_seed_is_idempotent(pipeline_conn):
    before = counts(pipeline_conn)
    seed(pipeline_conn, SAMPLE_DIR)
    assert counts(pipeline_conn) == before


def test_every_pdf_is_a_published_document_with_its_hash(pipeline_conn):
    rows = dict(pipeline_conn.execute(
        "SELECT source_uri, sha256 FROM pm.documents WHERE status = 'published'").fetchall())
    for pdf in SAMPLE_DIR.rglob("*.pdf"):
        rel = pdf.relative_to(SAMPLE_DIR).as_posix()
        assert rows[rel] == hashlib.sha256(pdf.read_bytes()).hexdigest(), rel


def test_document_types(pipeline_conn):
    by_type = dict(pipeline_conn.execute(
        "SELECT doc_type, count(*) FROM pm.documents GROUP BY doc_type").fetchall())
    assert by_type == {"project_summary": 5, "subcontract": 16, "work_order": 3, "change_order": 15}


def test_co_status_mix_and_credits(pipeline_conn):
    by_status = dict(pipeline_conn.execute(
        "SELECT status, count(*) FROM pm.change_orders GROUP BY status").fetchall())
    assert by_status == {"Approved": 10, "Pending": 3, "Rejected": 2}
    credits = {r[0]: r[1] for r in pipeline_conn.execute(
        "SELECT co_id, amount FROM pm.change_orders WHERE amount < 0")}
    assert credits == {"CO-2401-003": Decimal("-47250.00"), "CO-2404-003": Decimal("-36450.00")}


def test_sov_lines_sum_to_contract_value(pipeline_conn):
    rows = pipeline_conn.execute(
        """
        SELECT c.contract_id, c.contract_value, sum(s.amount)
        FROM pm.contracts c JOIN pm.sov_lines s USING (contract_id)
        GROUP BY c.contract_id, c.contract_value
        """).fetchall()
    assert len(rows) == 19
    assert [r for r in rows if r[1] != r[2]] == []


def test_co_line_items_sum_to_co_amount(pipeline_conn):
    rows = pipeline_conn.execute(
        """
        SELECT co.co_id, co.amount, sum(li.amount)
        FROM pm.change_orders co JOIN pm.co_line_items li USING (co_id)
        GROUP BY co.co_id, co.amount
        """).fetchall()
    assert len(rows) == 15
    assert [r for r in rows if r[1] != r[2]] == []


def test_contract_summary_matches_ground_truth(chatbot_conn, manifest):
    expected = {r["contract_number"]: r for r in read_csv("contracts.csv")}
    truth = {c["contract_number"]: c for p in manifest["projects"] for c in p["contracts"]}
    with project_scope(chatbot_conn, ALL):
        rows = chatbot_conn.execute(
            """
            SELECT contract_id, original_value, approved_change_total, pending_change_total,
                   current_contract_value, current_completion
            FROM api.contract_summary
            """).fetchall()
    assert len(rows) == 19
    for cid, original, approved, pending, current, completion in rows:
        e, t = expected[cid], truth[cid]
        assert original == money(e["contract_value"]), cid
        assert approved == money(e["approved_change_total"]), cid
        assert current == money(e["current_contract_value"]), cid
        assert pending == money(str(t["pending_change_total"])), cid
        assert completion.isoformat() == t["current_completion"], cid


@pytest.mark.parametrize("as_of, value", [
    ("2025-04-01", "1245000.00"),   # before CO-2401-001 was issued
    ("2025-04-17", "1245000.00"),   # issued and pending, not yet approved
    ("2025-04-18", "1400325.00"),   # approved that day
    ("2026-12-20", "1400325.00"),
])
def test_contract_value_as_of(chatbot_conn, as_of, value):
    with project_scope(chatbot_conn, ["PRJ-2401"]):
        row = chatbot_conn.execute(
            "SELECT contract_value, pending_change_total FROM api.contract_summary_as_of(%s) "
            "WHERE contract_id = 'SC-2401-01'", (as_of,)).fetchone()
    assert row[0] == Decimal(value)
    expected_pending = Decimal("155325.00") if as_of == "2025-04-17" else Decimal("0.00")
    assert row[1] == expected_pending


def test_as_of_today_equals_current_summary(chatbot_conn):
    with project_scope(chatbot_conn, ALL):
        current = chatbot_conn.execute(
            "SELECT contract_id, current_contract_value, pending_change_total, current_completion "
            "FROM api.contract_summary ORDER BY 1").fetchall()
        as_of = chatbot_conn.execute(
            "SELECT contract_id, contract_value, pending_change_total, completion "
            "FROM api.contract_summary_as_of('2030-01-01') ORDER BY 1").fetchall()
    assert as_of == current


def test_two_approved_cos_in_sequence(chatbot_conn):
    with project_scope(chatbot_conn, ["PRJ-2403"]):
        rows = chatbot_conn.execute(
            "SELECT co_id, contract_value_prior, revised_contract_value FROM api.change_orders "
            "WHERE contract_id = 'SC-2403-02' AND status = 'Approved' ORDER BY status_date").fetchall()
        summary = chatbot_conn.execute(
            "SELECT current_contract_value FROM api.contract_summary WHERE contract_id = 'SC-2403-02'"
        ).fetchone()[0]
    assert len(rows) == 2
    # The second CO's printed prior value carries the first one forward.
    assert rows[1][1] == rows[0][2]
    assert summary == rows[1][2]


def test_change_order_must_match_its_contracts_project(pipeline_conn):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pipeline_conn.execute(
            "INSERT INTO pm.change_orders (co_id, project_id, contract_id, amount, status) "
            "VALUES ('CO-TEST-1', 'PRJ-2402', 'SC-2401-01', 1, 'Pending')")


def test_chunk_needs_a_document_matched_to_the_same_project(pipeline_conn):
    doc = pipeline_conn.execute(
        "SELECT document_id FROM pm.documents WHERE project_id = 'PRJ-2401' LIMIT 1").fetchone()[0]
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pipeline_conn.execute(
            "INSERT INTO pm.chunks (document_id, project_id, page_start, page_end, text) "
            "VALUES (%s, 'PRJ-2402', 1, 1, 'x')", (doc,))


def test_unmatched_document_cannot_be_published(pipeline_conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        pipeline_conn.execute(
            "INSERT INTO pm.documents (sha256, source_uri, status) VALUES (%s, 'x.pdf', 'published')",
            ("0" * 64,))
