"""Stages 6 to 8 recorded in the step 1 schema: business rows, status history,
provenance, the review queue, reruns, and what the chatbot can read.

Each test gets an empty database of its own. The model's answers come from
the recorded fixtures (see tests/extract_helpers.py).
"""

import datetime as dt
from decimal import Decimal

import psycopg
import pytest

from pm_advisor.db.session import project_scope
from pm_advisor.evals.extraction import score_extraction
from pm_advisor.extract.publish import extract_into_db

from .extract_helpers import CO_2401_001, SC_2401_01, EditedExtractor
from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR, manifest

ALL = ["PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2404", "PRJ-2405"]


@pytest.fixture
def pipeline(empty_database):
    with psycopg.connect(empty_database["pm_pipeline"], autocommit=True) as conn:
        yield conn


@pytest.fixture
def chatbot(empty_database):
    with psycopg.connect(empty_database["pm_chatbot"], autocommit=True) as conn:
        yield conn


def counts(conn):
    tables = ["projects", "project_milestones", "budget_lines", "vendors", "contracts", "sov_lines",
              "change_orders", "co_line_items", "co_status_events", "field_provenance", "ingest_runs"]
    return {t: conn.execute(f"SELECT count(*) FROM pm.{t}").fetchone()[0] for t in tables}


def test_all_39_are_published_with_the_manifest_figures(pipeline):
    results, ledger = extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
    assert {r.status for r in results} == {"published"} and len(results) == 39
    assert score_extraction(results, manifest(), ledger).passed

    n = counts(pipeline)
    assert (n["projects"], n["contracts"], n["sov_lines"], n["change_orders"], n["co_line_items"]) == (
        5, 19, 172, 15, 35)
    m = manifest()["projects"]
    assert (n["project_milestones"], n["budget_lines"]) == (
        sum(len(p["milestones"]) for p in m), sum(len(p["budget_lines"]) for p in m))
    assert n["co_status_events"] == 15 + 12          # pending from issue, plus 12 decisions
    assert n["vendors"] == 13
    assert pipeline.execute(
        "SELECT status, count(*) FROM pm.documents GROUP BY 1").fetchall() == [("published", 39)]
    assert pipeline.execute(
        "SELECT stage, outcome, count(*) FROM pm.ingest_runs GROUP BY 1, 2 ORDER BY 1").fetchall() == [
        ("classify", "succeeded", 39), ("field_extract", "succeeded", 39), ("match", "succeeded", 39),
        ("publish", "succeeded", 39), ("text_layout", "succeeded", 39), ("validate", "succeeded", 39)]

    # Every business row points at the document it came from.
    for table in ("contracts", "sov_lines", "change_orders", "co_line_items", "co_status_events",
                  "project_milestones", "budget_lines"):
        assert pipeline.execute(f"SELECT count(*) FROM pm.{table} WHERE document_id IS NULL").fetchone()[0] == 0
    assert pipeline.execute("SELECT count(*) FROM pm.projects WHERE document_id IS NULL").fetchone()[0] == 0

    # Figures compared with the manifest through the database itself.
    for p in manifest()["projects"]:
        for c in p["contracts"]:
            row = pipeline.execute(
                "SELECT contract_value, completion, retainage_pct, notice_days FROM pm.contracts "
                "WHERE contract_id = %s", (c["contract_number"],)).fetchone()
            assert row == (Decimal(str(c["contract_value"])).quantize(Decimal("0.01")),
                           dt.date.fromisoformat(c["completion"]),
                           Decimal(str(c["retainage_pct"])).quantize(Decimal("0.01")), c["notice_days"])
            for co in c["change_orders"]:
                got = pipeline.execute(
                    "SELECT amount, status, status_date FROM pm.change_orders WHERE co_id = %s",
                    (co["co_number"],)).fetchone()
                assert got == (Decimal(str(co["amount"])).quantize(Decimal("0.01")), co["status"],
                               dt.date.fromisoformat(co["status_date"]) if co["status_date"] else None)


def test_contract_value_for_any_past_date_from_the_database(pipeline, chatbot):
    extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
    with project_scope(chatbot, ["PRJ-2401"]):
        def value(day):
            return chatbot.execute(
                "SELECT contract_value FROM api.contract_summary_as_of(%s) WHERE contract_id = 'SC-2401-01'",
                (day,)).fetchone()[0]
        assert value(dt.date(2025, 4, 1)) == Decimal("1245000.00")
        assert value(dt.date(2025, 4, 17)) == Decimal("1245000.00")
        assert value(dt.date(2025, 4, 18)) == Decimal("1400325.00")
    with project_scope(chatbot, ALL):
        current = dict(chatbot.execute(
            "SELECT contract_id, current_contract_value FROM api.contract_summary").fetchall())
    for p in manifest()["projects"]:
        for c in p["contracts"]:
            assert current[c["contract_number"]] == Decimal(str(c["current_contract_value"])).quantize(
                Decimal("0.01")), c["contract_number"]


def test_every_figure_cites_its_page(pipeline, chatbot):
    extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
    with project_scope(chatbot, ["PRJ-2401"]):
        page, quote = chatbot.execute(
            """SELECT page, quoted_span FROM api.field_provenance
               WHERE table_name = 'change_orders' AND row_key = 'CO-2401-003' AND column_name = 'amount'""").fetchone()
        assert page == 1 and "($47,250.00)" in quote
        cited = chatbot.execute(
            """SELECT d.source_uri FROM api.change_orders co JOIN api.documents d USING (document_id)
               WHERE co.co_id = 'CO-2401-003'""").fetchone()[0]
        assert cited.endswith("CO-2401-003_Pending.pdf")


def test_the_chatbot_sees_only_its_projects(pipeline, chatbot):
    extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
    with project_scope(chatbot, ["PRJ-2401", "PRJ-2403"]):
        projects = {r[0] for r in chatbot.execute("SELECT DISTINCT project_id FROM api.contracts")}
        assert projects == {"PRJ-2401", "PRJ-2403"}
        vendors = {r[0] for r in chatbot.execute("SELECT canonical_name FROM api.vendors")}
        assert "Pinnacle Roofing Systems, Inc." not in vendors           # PRJ-2402 only
    with project_scope(chatbot, []):
        assert chatbot.execute("SELECT count(*) FROM api.change_orders").fetchone()[0] == 0


def test_rerun_calls_no_model_and_adds_nothing(pipeline):
    extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
    before = counts(pipeline)
    again = EditedExtractor()
    results, _ = extract_into_db(pipeline, SAMPLE_DIR, again, PROJECTS_CSV)
    assert results == [] and again.calls == 0
    assert counts(pipeline) == before


def test_a_failed_check_waits_in_review_and_publishes_nothing(pipeline, chatbot):
    def edit(out):
        out["contract_value"] = {"value": "$1,254,000.00", "page": 1, "quote": "the sum of $1,254,000.00"}
    results, _ = extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor({"SC-2401-01_TerraFirm-Excavation": edit}),
                                 PROJECTS_CSV)
    status = {r.doc.rel_path: r.status for r in results}
    assert status[SC_2401_01] == "in_review" and status[CO_2401_001] == "in_review"
    assert pipeline.execute("SELECT count(*) FROM pm.contracts WHERE contract_id = 'SC-2401-01'").fetchone()[0] == 0
    assert pipeline.execute("SELECT count(*) FROM pm.change_orders WHERE co_id = 'CO-2401-001'").fetchone()[0] == 0

    queue = {q[0]: q for q in pipeline.execute(
        "SELECT source_uri, status, project_id, review_stage, reasons, checks FROM pm.review_queue").fetchall()}
    assert set(queue) == {SC_2401_01, CO_2401_001}
    uri, st, pid, stage, reasons, checks = queue[SC_2401_01]
    assert (st, pid, stage) == ("in_review", "PRJ-2401", "validate")
    assert any("schedule total = contract value" in r for r in reasons)
    assert any(c["check"] == "figures appear word for word on their page" and not c["ok"] for c in checks)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        chatbot.execute("SELECT * FROM pm.review_queue")
    with project_scope(chatbot, ALL):
        assert chatbot.execute(
            "SELECT count(*) FROM api.documents WHERE source_uri = %s", (SC_2401_01,)).fetchone()[0] == 0

    # Corrected (here: the model answers right next time, with a new prompt or
    # a reviewer's fix), the contract and then its change order are published.
    before = pipeline.execute("SELECT count(*) FROM pm.ingest_runs WHERE stage = 'field_extract'").fetchone()[0]
    pipeline.execute("DELETE FROM pm.ingest_runs WHERE stage = 'field_extract' AND document_id = "
                     "(SELECT document_id FROM pm.documents WHERE source_uri = %s)", (SC_2401_01,))
    results, _ = extract_into_db(pipeline, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
    assert {r.doc.rel_path: r.status for r in results} == {SC_2401_01: "published", CO_2401_001: "published"}
    assert pipeline.execute("SELECT count(*) FROM pm.review_queue").fetchone()[0] == 0
    assert pipeline.execute(
        "SELECT count(*) FROM pm.ingest_runs WHERE stage = 'field_extract'").fetchone()[0] == before
