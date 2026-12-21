"""The database itself keeps every PM inside their own projects.

These tests connect as the chatbot's login (a member of pm_chatbot) and use
the access list from pm_access.csv, as the chatbot will until the Simplifier
access service (component 11) replaces it.
"""

import psycopg
import pytest

from pm_advisor.db.session import ScopeError, project_scope
from pm_advisor.evals.access import PROJECT_SCOPED_VIEWS, run_access_suite


def visible_projects(conn, allowed, view="api.projects"):
    with project_scope(conn, allowed):
        return sorted(r[0] for r in conn.execute(f"SELECT DISTINCT project_id FROM {view}"))


# --- the suite from the design doc ------------------------------------------

def test_access_suite_has_zero_leaks(chatbot_conn, access_map, all_projects):
    result = run_access_suite(chatbot_conn, access_map, all_projects)
    assert result.leaks == []
    assert result.vendor_leaks == []
    assert result.missing == []
    # 4 users x 5 projects x (12 views + 2 as-of dates), plus one vendor check per user
    assert result.checks == 4 * 5 * 14 + 4


@pytest.mark.parametrize("view", [f"api.{v}" for v in PROJECT_SCOPED_VIEWS])
@pytest.mark.parametrize("user", ["PM-104", "PM-117", "PM-122", "PX-201"])
def test_each_user_sees_only_their_projects(chatbot_conn, access_map, user, view):
    seen = visible_projects(chatbot_conn, access_map[user], view)
    assert set(seen) <= set(access_map[user])


@pytest.mark.parametrize("user, expected", [
    ("PM-104", ["PRJ-2401", "PRJ-2403"]),
    ("PM-117", ["PRJ-2402", "PRJ-2405"]),
    ("PM-122", ["PRJ-2404"]),
    ("PX-201", ["PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2404", "PRJ-2405"]),
])
def test_project_lists(chatbot_conn, access_map, user, expected):
    assert access_map[user] == expected
    assert visible_projects(chatbot_conn, access_map[user]) == expected
    assert visible_projects(chatbot_conn, access_map[user], "api.contracts") == expected
    assert visible_projects(chatbot_conn, access_map[user], "api.documents") == expected


def test_executive_sees_all_figures(chatbot_conn, access_map):
    with project_scope(chatbot_conn, access_map["PX-201"]):
        n_contracts, n_cos = chatbot_conn.execute(
            "SELECT (SELECT count(*) FROM api.contracts), (SELECT count(*) FROM api.change_orders)"
        ).fetchone()
    assert (n_contracts, n_cos) == (19, 15)


# --- the example in the design doc -------------------------------------------

def test_priya_gets_no_figures_outside_her_projects(chatbot_conn, access_map):
    with project_scope(chatbot_conn, access_map["PM-104"]):
        for project in ("PRJ-2402", "PRJ-2404", "PRJ-2405"):
            for view in ("api.contract_summary", "api.change_orders", "api.sov_lines", "api.budget_lines"):
                n = chatbot_conn.execute(
                    f"SELECT count(*) FROM {view} WHERE project_id = %s", (project,)).fetchone()[0]
                assert n == 0, (project, view)
        # Asking by contract number for someone else's contract finds nothing.
        assert chatbot_conn.execute(
            "SELECT count(*) FROM api.contract_summary_as_of('2026-12-20') WHERE contract_id = 'SC-2404-01'"
        ).fetchone()[0] == 0


def test_shared_vendor_shows_only_her_contracts(chatbot_conn, access_map):
    # Granite Line works on PRJ-2401, PRJ-2403 and PRJ-2404.
    with project_scope(chatbot_conn, access_map["PX-201"]):
        everywhere = sorted(r[0] for r in chatbot_conn.execute(
            "SELECT contract_id FROM api.contracts WHERE vendor_name ILIKE 'Granite Line%'"))
    with project_scope(chatbot_conn, access_map["PM-104"]):
        hers = sorted(r[0] for r in chatbot_conn.execute(
            "SELECT contract_id FROM api.contracts WHERE vendor_name ILIKE 'Granite Line%'"))
    assert everywhere == ["SC-2401-02", "SC-2403-03", "SC-2404-01"]
    assert hers == ["SC-2401-02", "SC-2403-03"]


def test_vendors_without_a_visible_contract_are_hidden(chatbot_conn, access_map):
    with project_scope(chatbot_conn, access_map["PM-122"]):
        seen = {r[0] for r in chatbot_conn.execute("SELECT vendor_id FROM api.vendors")}
        theirs = {r[0] for r in chatbot_conn.execute("SELECT DISTINCT vendor_id FROM api.contracts")}
    assert seen == theirs and len(seen) == 4


# --- failing closed -------------------------------------------------------------

@pytest.mark.parametrize("view", [f"api.{v}" for v in PROJECT_SCOPED_VIEWS] + ["api.vendors"])
def test_no_access_list_means_no_rows(chatbot_conn, view):
    # No setting at all.
    assert chatbot_conn.execute(f"SELECT count(*) FROM {view}").fetchone()[0] == 0
    # An empty list.
    with project_scope(chatbot_conn, []):
        assert chatbot_conn.execute(f"SELECT count(*) FROM {view}").fetchone()[0] == 0


def test_unknown_user_sees_nothing(chatbot_conn):
    assert visible_projects(chatbot_conn, ["PRJ-9999"]) == []


def test_scope_does_not_outlive_its_transaction(chatbot_conn):
    with project_scope(chatbot_conn, ["PRJ-2401"]):
        assert chatbot_conn.execute("SELECT count(*) FROM api.projects").fetchone()[0] == 1
    # Same pooled connection, next request, no scope: nothing.
    assert chatbot_conn.execute("SELECT count(*) FROM api.projects").fetchone()[0] == 0
    assert chatbot_conn.execute(
        "SELECT coalesce(current_setting('app.allowed_projects', true), '')").fetchone()[0] == ""


def test_scope_refuses_an_open_transaction(chatbot_conn):
    chatbot_conn.autocommit = False
    chatbot_conn.execute("SELECT 1")
    with pytest.raises(ScopeError):
        with project_scope(chatbot_conn, ["PRJ-2401"]):
            pass
    chatbot_conn.rollback()


@pytest.mark.parametrize("bad", ["PRJ-2401,PRJ-2402", "PRJ-2401' OR '1'='1", "", " PRJ-2401", None])
def test_scope_rejects_malformed_ids(chatbot_conn, bad):
    with pytest.raises(ScopeError):
        with project_scope(chatbot_conn, [bad]):
            pass


# --- privileges -----------------------------------------------------------------

@pytest.mark.parametrize("statement", [
    "SELECT * FROM pm.contracts",
    "SELECT * FROM pm.access_snapshots",
    "INSERT INTO api.projects (project_id, name) VALUES ('PRJ-9999', 'x')",
    "UPDATE api.projects SET budget = 0",
    "UPDATE api.sov_lines SET amount = 0",
    "DELETE FROM api.change_orders",
])
def test_chatbot_cannot_touch_tables_or_write(chatbot_conn, statement):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with project_scope(chatbot_conn, ["PRJ-2401"]):
            chatbot_conn.execute(statement)


def test_every_project_view_is_in_the_suite(admin_conn):
    with_project = {r[0] for r in admin_conn.execute(
        "SELECT table_name FROM information_schema.columns "
        "WHERE table_schema = 'api' AND column_name = 'project_id'")}
    views = {r[0] for r in admin_conn.execute(
        "SELECT table_name FROM information_schema.views WHERE table_schema = 'api'")}
    assert with_project == set(PROJECT_SCOPED_VIEWS)
    assert views - with_project == {"vendors"}


def test_pipeline_sees_everything(pipeline_conn):
    assert pipeline_conn.execute("SELECT count(*) FROM pm.projects").fetchone()[0] == 5


def test_access_snapshots_belong_to_the_access_service(access_conn, pipeline_conn):
    access_conn.execute(
        "INSERT INTO pm.access_snapshots (user_id, project_ids, source) VALUES ('PM-104', %s, 'sample')",
        (["PRJ-2401", "PRJ-2403"],))
    assert access_conn.execute(
        "SELECT project_ids FROM pm.access_snapshots WHERE user_id = 'PM-104'").fetchone()[0] == [
        "PRJ-2401", "PRJ-2403"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        access_conn.execute("SELECT * FROM pm.contracts")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pipeline_conn.execute("SELECT * FROM pm.access_snapshots")
    access_conn.execute("DELETE FROM pm.access_snapshots WHERE user_id = 'PM-104'")


# --- search: the filter is inside the query, not after it ---------------------

@pytest.fixture
def sample_chunks(pipeline_conn):
    """Three chunks per project with near-identical embeddings."""
    docs = pipeline_conn.execute(
        "SELECT DISTINCT ON (project_id) document_id, project_id FROM pm.documents ORDER BY project_id").fetchall()
    ids = []
    for doc_id, project in docs:
        for i in range(3):
            vec = "[" + ",".join(["0.001"] * 1535 + [str(0.5 + i / 100)]) + "]"
            ids.append(pipeline_conn.execute(
                "INSERT INTO pm.chunks (document_id, project_id, doc_type, section_title, page_start, page_end,"
                " text, embedding, embedding_model) VALUES (%s,%s,'test','Liquidated damages',1,1,%s,%s,'test')"
                " RETURNING chunk_id",
                (doc_id, project, f"Liquidated damages clause for {project} #{i}", vec)).fetchone()[0])
    yield ids
    pipeline_conn.execute("DELETE FROM pm.chunks WHERE chunk_id = ANY (%s)", (ids,))


def test_vector_and_keyword_search_stay_in_scope(chatbot_conn, access_map, sample_chunks):
    query_vec = "[" + ",".join(["0.001"] * 1535 + ["0.5"]) + "]"
    with project_scope(chatbot_conn, access_map["PM-104"]):
        nearest = chatbot_conn.execute(
            "SELECT project_id FROM api.chunks ORDER BY embedding <=> %s::vector LIMIT 5",
            (query_vec,)).fetchall()
        keyword = chatbot_conn.execute(
            "SELECT project_id FROM api.chunks WHERE tsv @@ plainto_tsquery('english', 'liquidated damages')"
        ).fetchall()
    assert len(nearest) == 5       # filtered before the limit, so not thinned
    assert {r[0] for r in nearest} <= {"PRJ-2401", "PRJ-2403"}
    assert sorted({r[0] for r in keyword}) == ["PRJ-2401", "PRJ-2403"]
    assert len(keyword) == 6
