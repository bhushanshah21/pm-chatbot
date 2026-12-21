"""Step 2 recorded in the step 1 schema: documents, stage runs, the review
queue, reruns, and documents that a person or the ground truth has settled.

Each test gets an empty database of its own.
"""

import psycopg
import pytest

from pm_advisor.db.session import project_scope
from pm_advisor.evals.matching import expected_from_manifest
from pm_advisor.ingest.store import ingest_into_db
from pm_advisor.seed.load_manifest import seed

from .ingest_helpers import H, PROJECTS_CSV, SAMPLE_DIR, W, copy_library, copy_sample, manifest

ALL = ["PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2404", "PRJ-2405"]
CO_3 = f"{H}/03_change-orders/CO-2401-003_Pending.pdf"
SC_4 = f"{H}/02_contracts/SC-2401-04_Evergreen-Mechanical.pdf"
MISFILED = f"{W}/03_change-orders/CO-2401-003_Pending.pdf"


@pytest.fixture
def pipeline(empty_database):
    with psycopg.connect(empty_database["pm_pipeline"], autocommit=True) as conn:
        yield conn


@pytest.fixture
def chatbot(empty_database):
    with psycopg.connect(empty_database["pm_chatbot"], autocommit=True) as conn:
        yield conn


def doc(conn, source_uri):
    return conn.execute(
        """SELECT status, project_id, contract_id, co_id, match_method FROM pm.documents
           WHERE source_uri = %s""", (source_uri,)).fetchone()


def snapshot(conn):
    docs = conn.execute(
        """SELECT sha256, source_uri, doc_type, layout_variant, project_id, contract_id, co_id,
                  status, match_method, confidence, page_count FROM pm.documents ORDER BY sha256""").fetchall()
    runs = conn.execute("SELECT count(*) FROM pm.ingest_runs").fetchone()[0]
    return docs, runs


def test_all_39_sample_pdfs_are_recorded_on_the_right_project(pipeline):
    results, report = ingest_into_db(pipeline, SAMPLE_DIR, PROJECTS_CSV)
    assert report.written == {"matched": 39}
    assert report.runs == 39 * 3
    expected = expected_from_manifest(manifest())
    rows = pipeline.execute(
        """SELECT source_uri, doc_type, layout_variant, project_id, contract_id, co_id, status,
                  match_method, page_count FROM pm.documents""").fetchall()
    assert len(rows) == 39
    for uri, doc_type, layout, pid, cid, co_id, status, method, pages in rows:
        e = expected[uri]
        assert (doc_type, layout, pid, cid, co_id) == (
            e.doc_type, e.layout_variant, e.project_id, e.contract_id, e.co_id), uri
        assert (status, method) == ("matched", "path")
        assert pages >= 1
    assert pipeline.execute("SELECT count(*) FROM pm.projects").fetchone()[0] == 5
    assert pipeline.execute(
        "SELECT stage, outcome, count(*) FROM pm.ingest_runs GROUP BY 1, 2 ORDER BY 1").fetchall() == [
        ("classify", "succeeded", 39), ("match", "succeeded", 39), ("text_layout", "succeeded", 39)]


def test_text_and_tables_are_kept_with_page_numbers(pipeline):
    ingest_into_db(pipeline, SAMPLE_DIR, PROJECTS_CSV)
    out = pipeline.execute(
        """SELECT r.output FROM pm.ingest_runs r JOIN pm.documents d USING (document_id)
           WHERE d.contract_id = 'SC-2403-02' AND d.doc_type = 'subcontract'
             AND r.stage = 'text_layout'""").fetchone()[0]
    assert out["page_count"] == 3
    assert [p["page"] for p in out["pages"]] == [1, 2, 3]
    assert "ARTICLE 2 - SUBCONTRACT SUM" in out["pages"][0]["text"]
    [sov] = [t for t in out["tables"] if t["header"][0] == "Item"]
    assert sov["pages"] == [2, 3]
    assert len([r for r in sov["rows"] if r["cells"][0]]) == 34


def test_rerun_changes_nothing(pipeline):
    ingest_into_db(pipeline, SAMPLE_DIR, PROJECTS_CSV)
    before = snapshot(pipeline)
    _, report = ingest_into_db(pipeline, SAMPLE_DIR, PROJECTS_CSV)
    assert report.runs == 0
    assert snapshot(pipeline) == before


def test_misfiled_document_waits_in_review_and_no_reader_can_see_it(pipeline, chatbot, tmp_path):
    copy_library(tmp_path)
    (tmp_path / MISFILED).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / CO_3).rename(tmp_path / MISFILED)
    ingest_into_db(pipeline, tmp_path, PROJECTS_CSV)

    assert doc(pipeline, MISFILED) == ("in_review", None, None, None, "text_ids")
    queue = pipeline.execute("SELECT source_uri, status, reasons, candidates FROM pm.review_queue").fetchall()
    assert [(q[0], q[1]) for q in queue] == [(MISFILED, "in_review")]
    assert "path says PRJ-2402, page 1 says PRJ-2401" in queue[0][2][0]
    assert queue[0][3][0]["project_id"] == "PRJ-2401"
    assert pipeline.execute(
        "SELECT count(*) FROM pm.documents WHERE status = 'matched'").fetchone()[0] == 38

    # The chatbot can't read the queue, and nothing is citable before step 3 publishes it.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        chatbot.execute("SELECT * FROM pm.review_queue")
    with project_scope(chatbot, ALL):
        assert chatbot.execute("SELECT count(*) FROM api.documents").fetchone()[0] == 0

    # Filed in the right folder, the same file is matched again on the next run.
    (tmp_path / MISFILED).rename(tmp_path / CO_3)
    ingest_into_db(pipeline, tmp_path)
    assert doc(pipeline, CO_3) == ("matched", "PRJ-2401", "SC-2401-04", "CO-2401-003", "path")
    assert pipeline.execute("SELECT count(*) FROM pm.review_queue").fetchone()[0] == 0
    outcomes = pipeline.execute(
        """SELECT r.outcome FROM pm.ingest_runs r JOIN pm.documents d USING (document_id)
           WHERE d.source_uri = %s AND r.stage = 'match' ORDER BY r.run_id""", (CO_3,)).fetchall()
    assert [o[0] for o in outcomes] == ["review", "succeeded"]


def test_change_order_waits_for_its_contract_across_runs(pipeline, tmp_path):
    copy_sample(CO_3, tmp_path)
    ingest_into_db(pipeline, tmp_path, PROJECTS_CSV)
    assert doc(pipeline, CO_3) == ("pending_link", "PRJ-2401", "SC-2401-04", "CO-2401-003", "path")
    outcome, error = pipeline.execute(
        "SELECT outcome, error FROM pm.ingest_runs WHERE stage = 'match'").fetchone()
    assert outcome == "skipped" and "waiting for contract SC-2401-04" in error
    assert pipeline.execute("SELECT status FROM pm.review_queue").fetchall() == [("pending_link",)]

    copy_sample(SC_4, tmp_path)
    ingest_into_db(pipeline, tmp_path)
    assert doc(pipeline, SC_4) == ("matched", "PRJ-2401", "SC-2401-04", None, "path")
    assert doc(pipeline, CO_3) == ("matched", "PRJ-2401", "SC-2401-04", "CO-2401-003", "path")


def test_reviewer_decision_stands_on_rerun(pipeline, tmp_path):
    copy_sample(SC_4, tmp_path)
    copy_sample(CO_3, tmp_path, MISFILED)
    ingest_into_db(pipeline, tmp_path, PROJECTS_CSV)
    assert doc(pipeline, MISFILED)[0] == "in_review"
    # A reviewer confirms PRJ-2401 for the misfiled copy.
    pipeline.execute(
        """UPDATE pm.documents SET status = 'matched', project_id = 'PRJ-2401',
             contract_id = 'SC-2401-04', co_id = 'CO-2401-003', match_method = 'reviewer'
           WHERE source_uri = %s""", (MISFILED,))
    ingest_into_db(pipeline, tmp_path)
    assert doc(pipeline, MISFILED) == ("matched", "PRJ-2401", "SC-2401-04", "CO-2401-003", "reviewer")


def test_published_documents_are_left_alone(pipeline):
    seed(pipeline, SAMPLE_DIR)                     # the ground truth, all 39 published
    before = snapshot(pipeline)
    results, report = ingest_into_db(pipeline, SAMPLE_DIR, PROJECTS_CSV)
    assert results == [] and report.runs == 0
    assert snapshot(pipeline) == before


def test_unreadable_file_is_quarantined(pipeline, tmp_path):
    bad = tmp_path / H / "02_contracts" / "SC-2401-09_Broken.pdf"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"this is not a PDF")
    ingest_into_db(pipeline, tmp_path, PROJECTS_CSV)
    assert doc(pipeline, f"{H}/02_contracts/SC-2401-09_Broken.pdf") == ("quarantined", None, None, None, None)
    outcome, error = pipeline.execute(
        "SELECT outcome, error FROM pm.ingest_runs WHERE stage = 'text_layout'").fetchone()
    assert outcome == "failed" and error
