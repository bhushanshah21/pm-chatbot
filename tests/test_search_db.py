"""Stage 9 in the database: the index of the 39 published sample documents,
access rules on search, freshness, and recall@5 on the question set.

The index is built once for the module, with the free fake embedder; the
recorded extraction answers publish the documents (no API calls at all).
Tests that change data put it back.
"""

import shutil

import psycopg
import pytest

from pm_advisor.db.session import project_scope
from pm_advisor.evals.retrieval import load_questions, score_retrieval
from pm_advisor.extract.publish import extract_into_db
from pm_advisor.search.embed import EmbeddingError, FakeEmbedder
from pm_advisor.search.index import STAGE, index_published
from pm_advisor.search.query import freshness, search
from pm_advisor.seed.load_manifest import load_access_csv

from .conftest import fresh_database
from .extract_helpers import EditedExtractor
from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR, copy_sample

ALL = ["PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2404", "PRJ-2405"]
SC_2401_02 = "PRJ-2401_Harborview-Medical-Office/02_contracts/SC-2401-02_Granite-Line.pdf"
CO_2401_003 = "PRJ-2401_Harborview-Medical-Office/03_change-orders/CO-2401-003_Pending.pdf"
SUMMARY_2401 = "PRJ-2401_Harborview-Medical-Office/01_project/PRJ-2401_Project-Summary.pdf"


@pytest.fixture(scope="module")
def indexed(server_dsn):
    with fresh_database(server_dsn) as dsns:
        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            results, _ = extract_into_db(conn, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
            assert {r.status for r in results} == {"published"}
            report = index_published(conn, FakeEmbedder())
        yield dsns, report


@pytest.fixture
def pipeline(indexed):
    with psycopg.connect(indexed[0]["pm_pipeline"], autocommit=True) as conn:
        yield conn


@pytest.fixture
def chatbot(indexed):
    with psycopg.connect(indexed[0]["pm_chatbot"], autocommit=True) as conn:
        yield conn


def ask(conn, allowed, query, **kw):
    with project_scope(conn, allowed) as scoped:
        return search(scoped, query, FakeEmbedder(), **kw)


def test_every_published_document_is_indexed(indexed, pipeline):
    _, report = indexed
    assert report.documents == 39 and not report.failed
    assert report.chunks == pipeline.execute("SELECT count(*) FROM pm.chunks").fetchone()[0]
    assert pipeline.execute(
        "SELECT count(DISTINCT document_id) FROM pm.chunks").fetchone()[0] == 39
    assert pipeline.execute(
        "SELECT count(*) FROM pm.ingest_runs WHERE stage = %s AND outcome = 'succeeded'",
        (STAGE,)).fetchone()[0] == 39
    # Every chunk: its document's project, a context line, numbered from 1, an embedding.
    bad = pipeline.execute(
        """SELECT count(*) FROM pm.chunks c JOIN pm.documents d USING (document_id)
           WHERE c.project_id <> d.project_id OR c.doc_type <> d.doc_type OR c.context IS NULL
              OR c.embedding IS NULL OR c.embedding_model <> 'fake-hashed-words/1'""").fetchone()[0]
    assert bad == 0
    gaps = pipeline.execute(
        """SELECT document_id FROM pm.chunks GROUP BY document_id
           HAVING min(chunk_no) <> 1 OR max(chunk_no) <> count(*)"""
    ).fetchall()
    assert gaps == []
    kinds = dict(pipeline.execute("SELECT kind, count(*) FROM pm.chunks GROUP BY kind").fetchall())
    assert kinds["table"] >= 19 + 15 + 5          # every schedule, cost breakdown and budget table
    ctx = pipeline.execute(
        "SELECT context FROM pm.chunks c JOIN pm.documents d USING (document_id) WHERE d.co_id = 'CO-2401-003' "
        "LIMIT 1").fetchone()[0]
    assert ctx == ("CO-2401-003 change order on SC-2401-04 | PRJ-2401 Harborview Medical Office Building | "
                   "Evergreen Mechanical Services")


def test_rerun_does_nothing(pipeline):
    before = pipeline.execute("SELECT array_agg(chunk_id ORDER BY chunk_id) FROM pm.chunks").fetchone()[0]
    report = index_published(pipeline, FakeEmbedder())
    assert (report.documents, report.chunks) == (0, 0)
    assert pipeline.execute("SELECT array_agg(chunk_id ORDER BY chunk_id) FROM pm.chunks").fetchone()[0] == before


def test_search_finds_the_clause_and_cites_it(chatbot):
    hits = ask(chatbot, ["PRJ-2401", "PRJ-2403"], "How many days notice does Granite Line need for a claim?")
    assert len(hits) == 5
    top = [h for h in hits if h.contract_id == "SC-2401-02" and "within 7 calendar days" in " ".join(h.text.split())]
    assert top and top[0].citation == "SC-2401-02, pages 1-2"
    assert all(h.method in ("exact", "keyword") for h in hits)
    assert hits == sorted(hits, key=lambda h: -h.score)


def test_each_user_only_ever_gets_their_own_projects(chatbot, access_map):
    # Questions that name every project's vendors and documents.
    queries = ["Pinnacle Roofing payment terms", "Clearview glazing warranty", "Delta Process SCADA firewall",
               "Granite Line notice of claim", "TerraFirm liquidated damages", "CO-2402-003 overtime rejected",
               "Riverbend rooftop kitchen credit", "Cedar Point valves bypass pumping", "budget contingency"]
    for user, allowed in access_map.items():
        for q in queries:
            for h in ask(chatbot, sorted(allowed), q, k=20):
                assert h.project_id in allowed, (user, q, h.citation)
    assert ask(chatbot, [], "Granite Line notice of claim") == []


def test_priya_gets_nothing_from_projects_she_cant_see(chatbot):
    # Pinnacle Roofing only works on PRJ-2402.
    hits = ask(chatbot, ["PRJ-2401", "PRJ-2403"], "Pinnacle Roofing pay-when-paid terms", k=20)
    assert hits and all(h.project_id in ("PRJ-2401", "PRJ-2403") for h in hits)
    assert not any("Pinnacle" in h.context or "Pinnacle" in h.text for h in hits)


def test_filters_narrow_and_never_widen(chatbot):
    assert ask(chatbot, ["PRJ-2401"], "roof warranty", project_ids=["PRJ-2402"]) == []
    hits = ask(chatbot, ALL, "notice of claim", project_ids=["PRJ-2404"], k=10)
    assert hits and {h.project_id for h in hits} == {"PRJ-2404"}
    hits = ask(chatbot, ALL, "notice of claim", contract_ids=["SC-2401-02"], k=10)
    assert hits and {h.contract_id for h in hits} == {"SC-2401-02"}
    hits = ask(chatbot, ALL, "why did the contract go up", doc_types=["change_order"], k=10)
    assert hits and {h.doc_type for h in hits} == {"change_order"}
    # A change order's chunks carry its contract, so a contract filter finds them too.
    hits = ask(chatbot, ALL, "change order", contract_ids=["SC-2401-04"], doc_types=["change_order"], k=10)
    assert hits and {h.co_id for h in hits} == {"CO-2401-003"}


def test_chatbot_reads_only_through_the_api(chatbot):
    with project_scope(chatbot, ALL) as scoped:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            scoped.execute("SELECT 1 FROM pm.chunks LIMIT 1")
    with project_scope(chatbot, ["PRJ-2405"]) as scoped:
        projects = {r[0] for r in scoped.execute("SELECT DISTINCT project_id FROM api.chunks")}
    assert projects == {"PRJ-2405"}


def test_a_document_that_leaves_published_is_not_searchable(pipeline, chatbot):
    query = "Substitute VRF system for specified rooftop units"
    assert any(h.co_id == "CO-2401-003" for h in ask(chatbot, ["PRJ-2401"], query))
    pipeline.execute("UPDATE pm.documents SET status = 'in_review' WHERE co_id = 'CO-2401-003'")
    try:
        assert not any(h.co_id == "CO-2401-003" for h in ask(chatbot, ["PRJ-2401"], query, k=20))
        assert not any(h.co_id == "CO-2401-003"
                       for h in ask(chatbot, ["PRJ-2401"], query, k=20, keyword_only=True))
        with project_scope(chatbot, ["PRJ-2401"]) as scoped:
            f = freshness(scoped)["PRJ-2401"]
        assert (f.published_documents, f.documents_waiting) == (7, 1)
    finally:
        pipeline.execute("UPDATE pm.documents SET status = 'published' WHERE co_id = 'CO-2401-003'")


def test_freshness_is_per_allowed_project(chatbot):
    with project_scope(chatbot, ["PRJ-2401", "PRJ-2403"]) as scoped:
        f = freshness(scoped)
    assert set(f) == {"PRJ-2401", "PRJ-2403"}
    assert (f["PRJ-2401"].published_documents, f["PRJ-2403"].published_documents) == (8, 10)
    assert f["PRJ-2401"].documents_waiting == 0 and f["PRJ-2401"].last_published_at is not None
    with project_scope(chatbot, []) as scoped:
        assert freshness(scoped) == {}


def test_keyword_only_search_works_without_an_embedding(chatbot):
    hits = ask(chatbot, ["PRJ-2401"], "liquidated damages TerraFirm", keyword_only=True)
    assert hits and all(h.method == "keyword" and h.vector_rank is None for h in hits)
    assert hits[0].contract_id == "SC-2401-01"


def test_another_embedding_model_finds_nothing(chatbot):
    other = FakeEmbedder(model="some-other-model")
    with project_scope(chatbot, ALL) as scoped:
        assert search(scoped, "notice of claim", other) == []


def test_bad_arguments_are_refused(chatbot):
    with project_scope(chatbot, ALL) as scoped:
        with pytest.raises(psycopg.errors.RaiseException, match="p_k"):
            search(scoped, "notice", FakeEmbedder(), k=0)
    with project_scope(chatbot, ALL) as scoped:
        with pytest.raises(psycopg.errors.RaiseException, match="p_method"):
            search(scoped, "notice", FakeEmbedder(), method="fast")


def test_recall_at_5_meets_the_gate(chatbot):
    score = score_retrieval(chatbot, FakeEmbedder(), load_questions(), load_access_csv(SAMPLE_DIR))
    print("\n".join(score.lines()))
    assert score.total == 60 and not score.unanswerable
    assert score.passed, "\n".join(score.lines())


# -- re-indexing, in a database of its own ------------------------------------

class BrokenEmbedder(FakeEmbedder):
    def embed(self, texts):
        raise EmbeddingError("service unavailable")


def test_a_new_model_replaces_chunks_and_a_failure_writes_none(server_dsn, tmp_path):
    lib = tmp_path / "lib"
    for rel in (SUMMARY_2401, SC_2401_02, CO_2401_003):
        copy_sample(rel, lib)
    shutil.copyfile(PROJECTS_CSV, tmp_path / "projects.csv")
    with fresh_database(server_dsn) as dsns, psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
        extract_into_db(conn, lib, EditedExtractor(), tmp_path / "projects.csv")
        published = conn.execute("SELECT count(*) FROM pm.documents WHERE status = 'published'").fetchone()[0]

        report = index_published(conn, BrokenEmbedder(model="broken"))
        assert report.documents == 0 and len(report.failed) == published
        assert conn.execute("SELECT count(*) FROM pm.chunks").fetchone()[0] == 0
        assert conn.execute(f"SELECT count(*) FROM pm.ingest_runs WHERE stage = '{STAGE}' "
                            "AND outcome = 'failed'").fetchone()[0] == published

        first = index_published(conn, FakeEmbedder())
        n = conn.execute("SELECT count(*) FROM pm.chunks").fetchone()[0]
        assert first.documents == published and n == first.chunks

        second = index_published(conn, FakeEmbedder(model="fake-hashed-words/2"))
        assert second.documents == published
        assert conn.execute("SELECT embedding_model, count(*) FROM pm.chunks GROUP BY 1").fetchall() == [
            ("fake-hashed-words/2", n)]


def test_command_line(indexed, capsys):
    from pm_advisor.search.__main__ import main

    dsns, _ = indexed
    assert main(["index", "--dsn", dsns["pm_pipeline"], "--embedder", "fake"]) == 0
    assert "indexed 0 documents" in capsys.readouterr().out
    assert main(["ask", "--dsn", dsns["pm_chatbot"], "--embedder", "fake", "--user", "PM-104",
                 "Which change added the mezzanine at the warehouse office?"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("1. CO-2403-002, page 1")
    assert main(["eval", "--dsn", dsns["pm_chatbot"], "--embedder", "fake"]) == 0
    assert "retrieval recall@5: " in capsys.readouterr().out
