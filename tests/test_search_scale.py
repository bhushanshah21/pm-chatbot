"""Filtered vector search with many chunks: results stay complete.

20,000 synthetic chunks over 50 projects, so one PM's project holds 2% of
them. An HNSW index that only filters the rows it returns (40 by default)
finds almost none of that PM's chunks; the design needs the filter applied
inside the search. With pgvector 0.8, iterative index scans keep going until
enough rows pass. This file shows both: the plain index scan losing rows,
and api.search_chunks returning every one, matching an exact search.

The vectors are cheap to make and spread out enough for HNSW: each chunk is
the sum of one of 48 base vectors and an elementwise product of two others.
"""

import psycopg
import pytest

from pm_advisor.db.session import project_scope

from .conftest import fresh_database

PROJECTS = 50
CHUNKS = 20000
BASES = 48
MODEL = "synthetic/1"
K = 10
TARGET = "SYN-07"


@pytest.fixture(scope="module")
def big(server_dsn):
    with fresh_database(server_dsn) as dsns:
        with psycopg.connect(dsns["admin"], autocommit=True) as admin:
            admin.execute("SET ROLE pm_owner")
            # The project and document indexes would let the planner skip
            # HNSW at this size (and get an exact answer that way), so drop
            # them here: these tests are about the vector index.
            admin.execute("DROP INDEX pm.chunks_project_idx")
            admin.execute("DROP INDEX pm.chunks_document_idx")
            admin.execute("ALTER TABLE pm.chunks DROP CONSTRAINT chunks_document_chunk_no")
            admin.execute("DROP INDEX pm.chunks_embedding_idx")
        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            conn.execute(
                """INSERT INTO pm.projects (project_id, name)
                   SELECT format('SYN-%%s', lpad(i::text, 2, '0')), format('Synthetic project %%s', i)
                   FROM generate_series(0, %s - 1) i""", (PROJECTS,))
            conn.execute(
                """INSERT INTO pm.documents (sha256, source_uri, doc_type, project_id, status)
                   SELECT md5(p.project_id) || md5(p.project_id || 'x'), p.project_id || '.pdf', 'subcontract',
                          p.project_id, 'published'
                   FROM pm.projects p WHERE p.project_id LIKE 'SYN-%'""")
            conn.execute(
                """CREATE TEMP TABLE bases AS
                   SELECT b, ('[' || array_to_string(ARRAY(
                             SELECT round((random() - 0.5)::numeric, 4) FROM generate_series(1, 1536) g
                             WHERE b >= 0), ',') || ']')::vector AS v
                   FROM generate_series(0, %s - 1) b""", (BASES,))
            conn.execute(
                """INSERT INTO pm.chunks (document_id, project_id, doc_type, chunk_no, section_title, page_start,
                                          page_end, text, context, embedding, embedding_model)
                   SELECT d.document_id, d.project_id, 'subcontract', s.n, 'Synthetic', 1, 1,
                          'synthetic chunk ' || s.n, 'synthetic', b1.v + (b2.v * b3.v), %s
                   FROM (SELECT n, n %% %s AS p, (random() * (%s - 1))::int AS i,
                                (random() * (%s - 1))::int AS j, (random() * (%s - 1))::int AS k
                         FROM generate_series(1, %s) n) s
                   JOIN pm.documents d ON d.project_id = format('SYN-%%s', lpad(s.p::text, 2, '0'))
                   JOIN bases b1 ON b1.b = s.i JOIN bases b2 ON b2.b = s.j JOIN bases b3 ON b3.b = s.k""",
                (MODEL, PROJECTS, BASES, BASES, BASES, CHUNKS))
            query = conn.execute(
                "SELECT (b1.v + b2.v * b3.v)::text FROM bases b1, bases b2, bases b3 "
                "WHERE b1.b = 1 AND b2.b = 2 AND b3.b = 3").fetchone()[0]
        with psycopg.connect(dsns["admin"], autocommit=True) as admin:
            admin.execute("SET ROLE pm_owner")
            admin.execute("SET maintenance_work_mem = '256MB'")
            admin.execute("CREATE INDEX chunks_embedding_idx ON pm.chunks USING hnsw (embedding vector_cosine_ops)")
            admin.execute("ANALYZE pm.chunks")
            version = admin.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()[0]
        yield dsns, query, tuple(int(x) for x in version.split("-")[0].split("."))


def vector_search(conn, query, method):
    with project_scope(conn, [TARGET]) as scoped:
        scoped.execute("SET LOCAL enable_seqscan = off")
        rows = scoped.execute(
            "SELECT chunk_id, project_id, method FROM api.search_chunks(NULL, %s::vector, %s, %s, "
            "p_method => %s)", (query, MODEL, K, method)).fetchall()
    return rows


def test_the_set_is_large_and_the_target_is_small(big):
    dsns, _, _ = big
    with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
        total, target = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE project_id = %s) FROM pm.chunks", (TARGET,)).fetchone()
    assert total == CHUNKS and target == CHUNKS // PROJECTS


def test_plain_index_scan_loses_rows_and_iterative_scan_keeps_them(big):
    dsns, query, version = big
    if version < (0, 8):
        pytest.skip(f"pgvector {version} has no iterative index scans")
    sql = ("SELECT chunk_id FROM pm.chunks WHERE project_id = %s ORDER BY embedding <=> %s::vector LIMIT %s")
    with psycopg.connect(dsns["pm_pipeline"]) as conn:
        conn.execute("SET enable_seqscan = off")
        plan = "\n".join(r[0] for r in conn.execute("EXPLAIN " + sql, (TARGET, query, K)))
        assert "chunks_embedding_idx" in plan
        conn.execute("SET hnsw.iterative_scan = off")
        thinned = conn.execute(sql, (TARGET, query, K)).fetchall()
        conn.execute("SET hnsw.iterative_scan = relaxed_order")
        complete = conn.execute(sql, (TARGET, query, K)).fetchall()
    assert len(thinned) < K          # the problem the design warns about
    assert len(complete) == K


def test_search_is_complete_through_the_index_and_matches_exact(big):
    dsns, query, version = big
    with psycopg.connect(dsns["pm_chatbot"], autocommit=True) as conn:
        # The chatbot's path (api view, row-level security) can use the index.
        with project_scope(conn, [TARGET]) as scoped:
            scoped.execute("SET LOCAL enable_seqscan = off")
            plan = "\n".join(r[0] for r in scoped.execute(
                "EXPLAIN SELECT c.chunk_id FROM api.chunks c WHERE c.embedding IS NOT NULL "
                "AND c.embedding_model = %s ORDER BY c.embedding <=> %s::vector LIMIT 80", (MODEL, query)))
        assert "chunks_embedding_idx" in plan, plan
        exact = vector_search(conn, query, "exact")
        indexed = vector_search(conn, query, "index")
        auto = vector_search(conn, query, "auto")
    assert len(exact) == K and {r[1] for r in exact} == {TARGET}
    assert {r[2] for r in exact} == {"exact"}
    assert len(indexed) == K and {r[1] for r in indexed} == {TARGET}
    if version >= (0, 8):
        # The index alone found enough rows: no fallback to the exact search.
        assert {r[2] for r in indexed} == {"index"}
        overlap = len({r[0] for r in exact} & {r[0] for r in indexed})
        assert overlap >= K * 0.8, f"HNSW found {overlap} of the exact top {K}"
    else:
        assert {r[2] for r in indexed} == {"index+exact"}
        assert [r[0] for r in indexed] == [r[0] for r in exact]
    # 400 visible chunks is under the exact limit, so auto compares them all.
    assert auto == exact


def test_auto_uses_the_index_when_the_caller_sees_a_lot(big):
    dsns, query, version = big
    with psycopg.connect(dsns["pm_chatbot"], autocommit=True) as conn:
        everyone = [f"SYN-{i:02d}" for i in range(PROJECTS)]
        with project_scope(conn, everyone) as scoped:
            rows = scoped.execute(
                "SELECT chunk_id, method FROM api.search_chunks(NULL, %s::vector, %s, %s, p_exact_limit => 1000)",
                (query, MODEL, K)).fetchall()
    assert len(rows) == K
    assert {r[1] for r in rows} <= {"index", "index+exact"}
    if version >= (0, 8):
        assert {r[1] for r in rows} == {"index"}


def test_search_settings_are_put_back(big):
    dsns, query, version = big
    if version < (0, 8):
        pytest.skip("no hnsw.iterative_scan setting before pgvector 0.8")
    with psycopg.connect(dsns["pm_chatbot"], autocommit=True) as conn:
        with project_scope(conn, [TARGET]) as scoped:
            scoped.execute("SET LOCAL hnsw.iterative_scan = off")
            scoped.execute("SELECT count(*) FROM api.search_chunks(NULL, %s::vector, %s, %s, p_method => 'index')",
                           (query, MODEL, K))
            assert scoped.execute("SHOW hnsw.iterative_scan").fetchone()[0] == "off"
            assert scoped.execute("SHOW hnsw.ef_search").fetchone()[0] == "40"
