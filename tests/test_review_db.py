"""Step 4 on Postgres: a planted wrong value waits in the review queue, the
reviewer's fix is published and saved as ground truth, every action is in an
append-only audit trail, and nothing in review reaches the chatbot.

The screen is driven like a browser (tests/review_helpers.py) and connects
as the review screen's own login, a member of pm_review. Each test gets an
empty database of its own.
"""

from __future__ import annotations

import json
from decimal import Decimal

import psycopg
import pytest

from pm_advisor.db.session import project_scope
from pm_advisor.extract.client import FixtureExtractor
from pm_advisor.extract.publish import extract_into_db
from pm_advisor.review.demo import PlantedExtractor, _sum_typo, demo_library
from pm_advisor.review.service import ReviewService
from pm_advisor.review.store import PgReviewStore, export_ground_truth
from pm_advisor.review.web import LocalPdfStore, ReviewApp, header_identity

from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR
from .review_helpers import REVIEWER, ROLES, SECOND, Browser, doc_link

SC1 = "SC-2401-01_TerraFirm-Excavation.pdf"
CO1 = "CO-2401-001_Approved.pdf"
SC1_STEM = "SC-2401-01_TerraFirm-Excavation"


@pytest.fixture
def db(empty_database):
    return empty_database


@pytest.fixture
def pipeline(db):
    with psycopg.connect(db["pm_pipeline"], autocommit=True) as conn:
        yield conn


@pytest.fixture
def reviewer_conn(db):
    with psycopg.connect(db["pm_review"], autocommit=True) as conn:
        yield conn


@pytest.fixture
def chatbot(db):
    with psycopg.connect(db["pm_chatbot"], autocommit=True) as conn:
        yield conn


def screen(db, root=SAMPLE_DIR):
    store = PgReviewStore(lambda: psycopg.connect(db["pm_review"], autocommit=True))
    return ReviewApp(ReviewService(store, ROLES), header_identity(), LocalPdfStore(root), secret=b"test")


def planted():
    return PlantedExtractor({SC1_STEM: _sum_typo})


def doc_status(conn, name):
    return conn.execute("SELECT status, match_method FROM pm.documents WHERE source_uri LIKE %s",
                        ("%/" + name,)).fetchone()


def test_a_planted_wrong_value_is_queued_fixed_and_saved_as_ground_truth(db, pipeline, reviewer_conn, chatbot,
                                                                         tmp_path):
    results, _ = extract_into_db(pipeline, SAMPLE_DIR, planted(), PROJECTS_CSV)
    assert sorted(r.doc.rel_path.rsplit("/", 1)[1] for r in results if r.status == "in_review") == [CO1, SC1]

    app = screen(db)
    me, other = Browser(app, REVIEWER), Browser(app, SECOND)
    queue = me.page("/")
    assert "2 documents waiting" in queue and "contract_value &#x27;$1,254,000.00&#x27; on page 1" in queue
    link = doc_link(queue, SC1)
    html = me.page(link)
    assert "schedule total = contract value" in html

    form = me.form_of(html, f"{link}/save")
    form["f:contract_value:value"] = "$1,245,000.00"
    html = me.post(f"{link}/save", form)[2].decode()
    assert "checks pass on the corrected figures" in html
    assert "needs to approve it too" in me.post(f"{link}/approve", me.form_of(html, f"{link}/approve"))[2].decode()
    assert doc_status(pipeline, SC1)[0] == "in_review"
    html = other.post(f"{link}/approve", other.form_of(other.page(link), f"{link}/approve"))[2].decode()
    assert "Published" in html and "CO-2401-001_Approved.pdf" in html

    # The fix is in the business tables, with its provenance and the reviewer's run.
    assert doc_status(pipeline, SC1)[0] == "published"
    assert pipeline.execute("SELECT contract_value FROM pm.contracts WHERE contract_id = 'SC-2401-01'"
                            ).fetchone()[0] == Decimal("1245000.00")
    assert pipeline.execute("SELECT count(*) FROM pm.sov_lines WHERE contract_id = 'SC-2401-01'").fetchone()[0] > 0
    span, run_stage, run_key = pipeline.execute(
        """SELECT p.quoted_span, r.stage, r.input_key FROM pm.field_provenance p JOIN pm.ingest_runs r USING (run_id)
           WHERE p.table_name = 'contracts' AND p.row_key = 'SC-2401-01' AND p.column_name = 'contract_value'"""
    ).fetchone()
    assert "$1,245,000.00" in span and (run_stage, run_key) == ("validate", "reviewer")

    # Every action audited with who, when, old and new.
    rows = reviewer_conn.execute(
        """SELECT actor, action, target, old_value, new_value, at FROM pm.review_actions ORDER BY action_id"""
    ).fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        (REVIEWER, "correct", "contract_value"), (REVIEWER, "approve", None), (SECOND, "approve", None),
        (SECOND, "publish", None)]
    assert (rows[0][3]["value"], rows[0][4]["value"]) == ("$1,254,000.00", "$1,245,000.00")
    assert all(r[5] is not None for r in rows)
    assert reviewer_conn.execute(
        "SELECT model_value->>'value', value->>'value', corrected_by FROM pm.review_corrections").fetchall() == [
        ("$1,254,000.00", "$1,245,000.00", REVIEWER)]

    # Ground truth: the published answer, exportable as a recorded answer for the evals.
    out, paths, by = reviewer_conn.execute(
        "SELECT output, corrected_paths, reviewed_by FROM pm.ground_truth").fetchone()
    assert out["contract_value"]["value"] == "$1,245,000.00" and paths == ["contract_value"]
    assert by == [REVIEWER, SECOND]
    assert export_ground_truth(reviewer_conn, tmp_path / "gt") == 1
    rec = json.loads((tmp_path / "gt" / f"{SC1_STEM}.json").read_text())
    assert rec["model"] == "reviewer" and rec["output"]["contract_value"]["value"] == "$1,245,000.00"
    assert len(FixtureExtractor(tmp_path / "gt").by_sha) == 1

    # The chatbot sees the corrected figure, and nothing of the review.
    with project_scope(chatbot, ["PRJ-2401"]):
        assert chatbot.execute("SELECT contract_value FROM api.contracts WHERE contract_id = 'SC-2401-01'"
                               ).fetchone()[0] == Decimal("1245000.00")
    for table in ("review_actions", "review_corrections", "ground_truth", "review_queue"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            chatbot.execute(f"SELECT * FROM pm.{table}")

    # The change order that waited on the contract goes live on the next pipeline run, as read.
    extract_into_db(pipeline, SAMPLE_DIR, planted(), PROJECTS_CSV)
    assert doc_status(pipeline, CO1)[0] == "published"
    assert pipeline.execute("SELECT count(*) FROM pm.review_queue").fetchone()[0] == 0
    assert pipeline.execute("SELECT contract_value FROM pm.contracts WHERE contract_id = 'SC-2401-01'"
                            ).fetchone()[0] == Decimal("1245000.00")


def test_the_audit_trail_is_append_only(db, pipeline, reviewer_conn):
    extract_into_db(pipeline, SAMPLE_DIR, planted(), PROJECTS_CSV)
    app = screen(db)
    me = Browser(app, REVIEWER)
    link = doc_link(me.page("/"), SC1)
    form = me.form_of(me.page(link), f"{link}/save")
    form["f:vendor_contact:value"] = "Ortega"
    me.post(f"{link}/save", form)
    assert reviewer_conn.execute("SELECT count(*) FROM pm.review_actions").fetchone()[0] == 1

    for conn, sql in ((reviewer_conn, "UPDATE pm.review_actions SET actor = 'someone else'"),
                      (reviewer_conn, "DELETE FROM pm.review_actions"),
                      (pipeline, "DELETE FROM pm.review_actions"),
                      (pipeline, "INSERT INTO pm.review_actions (document_id, actor, actor_role, action) "
                                 "SELECT document_id, 'x', 'x', 'approve' FROM pm.documents LIMIT 1")):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
    with psycopg.connect(db["admin"], autocommit=True) as admin:
        admin.execute("SET ROLE pm_owner")
        with pytest.raises(psycopg.errors.RaiseException, match="audit trail"):
            admin.execute("TRUNCATE pm.review_actions CASCADE")
    assert reviewer_conn.execute("SELECT count(*) FROM pm.review_actions").fetchone()[0] == 1


def test_a_reviewer_held_document_is_left_alone_by_the_pipeline(db, pipeline):
    extract_into_db(pipeline, SAMPLE_DIR, planted(), PROJECTS_CSV)
    me = Browser(screen(db), REVIEWER)
    link = doc_link(me.page("/"), SC1)
    form = me.form_of(me.page(link), f"{link}/save")
    form["f:vendor_contact:value"] = "Ortega"
    me.post(f"{link}/save", form)
    before = pipeline.execute("SELECT updated_at FROM pm.documents WHERE source_uri LIKE %s", ("%/" + SC1,)).fetchone()
    # The model answers right this time, but a person has started on the file: the pipeline leaves it.
    extract_into_db(pipeline, SAMPLE_DIR, PlantedExtractor({}), PROJECTS_CSV)
    assert doc_status(pipeline, SC1)[0] == "in_review"
    assert pipeline.execute("SELECT updated_at FROM pm.documents WHERE source_uri LIKE %s",
                            ("%/" + SC1,)).fetchone() == before


def test_a_rejected_document_stays_out(db, pipeline):
    extract_into_db(pipeline, SAMPLE_DIR, planted(), PROJECTS_CSV)
    me = Browser(screen(db), REVIEWER)
    link = doc_link(me.page("/"), SC1)
    form = me.form_of(me.page(link), f"{link}/reject")
    me.post(f"{link}/reject", {**form, "note": "Superseded by the signed copy"})
    assert doc_status(pipeline, SC1)[0] == "rejected"
    extract_into_db(pipeline, SAMPLE_DIR, PlantedExtractor({}), PROJECTS_CSV)
    assert doc_status(pipeline, SC1)[0] == "rejected"
    assert pipeline.execute("SELECT count(*) FROM pm.contracts WHERE contract_id = 'SC-2401-01'").fetchone()[0] == 0
    assert SC1 not in me.page("/")


def test_a_misfiled_document_is_matched_by_the_reviewer_and_published(db, pipeline, tmp_path):
    root = demo_library(tmp_path / "library")
    extract_into_db(pipeline, root, PlantedExtractor({}), PROJECTS_CSV)
    assert doc_status(pipeline, "CO-2401-003_Pending.pdf")[0] == "in_review"
    me = Browser(screen(db, root), REVIEWER)
    link = doc_link(me.page("/"), "CO-2401-003_Pending.pdf")
    html = me.page(link)
    assert "path says PRJ-2402, page 1 says PRJ-2401" in html
    form = me.form_of(html, f"{link}/reassign")
    html = me.post(f"{link}/reassign", {**form, "project_id": "PRJ-2401", "contract_id": "SC-2401-04",
                                        "co_id": "CO-2401-003"})[2].decode()
    assert "goes back to the pipeline" in html
    assert doc_status(pipeline, "CO-2401-003_Pending.pdf") == ("matched", "reviewer")

    extract_into_db(pipeline, root, PlantedExtractor({}), PROJECTS_CSV)
    assert doc_status(pipeline, "CO-2401-003_Pending.pdf") == ("published", "reviewer")
    assert pipeline.execute("SELECT project_id, contract_id, status FROM pm.change_orders WHERE co_id = 'CO-2401-003'"
                            ).fetchone() == ("PRJ-2401", "SC-2401-04", "Pending")
