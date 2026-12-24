-- 0009: step 5, search (stage 9: chunk, embed, search).
--
-- 1. Chunks get their place in the document (chunk_no), their kind (text or
--    table), a context line naming the document, project and vendor, and a
--    token estimate. The keyword index now covers the context line too, so a
--    clause is found by its vendor's or project's name. A document's chunks
--    are replaced together when it is indexed again.
-- 2. api.chunks also gives each chunk's contract, change order and file, so
--    the chatbot can cite and filter by them. Still only published documents.
-- 3. api.search_chunks: hybrid search, vector and keyword, merged by
--    reciprocal rank fusion. Every filter (the PM's projects through RLS,
--    and the caller's narrower project, contract and type filters) is
--    applied inside both searches, never after them, so results are not
--    silently thinned. How the vector half runs:
--      exact  every visible chunk is compared (always complete). Used when
--             the caller can see at most p_exact_limit chunks, which on the
--             sample and at 1,000 to 5,000 documents is nearly always.
--      index  the HNSW index. With pgvector 0.8 or later, iterative index
--             scans (hnsw.iterative_scan = relaxed_order) keep scanning
--             until enough rows pass the filters; the results are then put
--             back in exact distance order. Older pgvector has no iterative
--             scans, so the search widens ef_search instead. Either way, if
--             the index still returns fewer rows than asked for, the exact
--             search runs instead.
-- 4. api.project_freshness: per allowed project, when its last document was
--    published and how many wait in review, so answers can say "as of" and
--    "one document for this project is still in review".

SET ROLE pm_owner;

DROP VIEW api.chunks;

ALTER TABLE pm.chunks
  ADD COLUMN chunk_no        integer,
  ADD COLUMN kind            text NOT NULL DEFAULT 'text' CHECK (kind IN ('text', 'table')),
  ADD COLUMN context         text,
  ADD COLUMN token_estimate  integer,
  ADD COLUMN stage_version   text;
ALTER TABLE pm.chunks ADD CONSTRAINT chunks_document_chunk_no UNIQUE (document_id, chunk_no);

ALTER TABLE pm.chunks DROP COLUMN tsv;
ALTER TABLE pm.chunks ADD COLUMN tsv tsvector GENERATED ALWAYS AS (
  to_tsvector('english', coalesce(context, '') || ' ' || coalesce(section_title, '') || ' ' || text)) STORED;
CREATE INDEX chunks_tsv_idx ON pm.chunks USING gin (tsv);
CREATE INDEX chunks_document_idx ON pm.chunks (document_id);

CREATE VIEW api.chunks WITH (security_invoker = false) AS
SELECT ch.chunk_id, ch.document_id, ch.project_id, d.contract_id, d.co_id, ch.doc_type, ch.chunk_no, ch.kind,
       ch.section_title, ch.page_start, ch.page_end, ch.context, ch.text, ch.tsv, ch.embedding,
       ch.embedding_model, d.source_uri
FROM pm.chunks ch
JOIN pm.documents d ON d.document_id = ch.document_id AND d.status = 'published';

CREATE FUNCTION api.search_chunks(
  p_query            text,
  p_embedding        vector(1536),
  p_embedding_model  text,
  p_k                integer DEFAULT 5,
  p_project_ids      text[]  DEFAULT NULL,     -- narrows the PM's projects; can't widen them
  p_contract_ids     text[]  DEFAULT NULL,
  p_doc_types        text[]  DEFAULT NULL,
  p_method           text    DEFAULT 'auto',   -- auto, exact or index
  p_exact_limit      integer DEFAULT 20000)
RETURNS TABLE (
  chunk_id       bigint,
  document_id    uuid,
  project_id     text,
  contract_id    text,
  co_id          text,
  doc_type       text,
  kind           text,
  section_title  text,
  page_start     integer,
  page_end       integer,
  context        text,
  text           text,
  source_uri     text,
  vector_rank    integer,
  keyword_rank   integer,
  score          double precision,
  method         text)
LANGUAGE plpgsql VOLATILE SECURITY INVOKER
SET search_path = pg_catalog, public
AS $fn$
DECLARE
  n_cand     integer;
  v_method   text := 'none';
  v_ids      bigint[] := '{}';
  k_ids      bigint[] := '{}';
  tsq        tsquery;
  visible    integer;
  old_iter   text;
  old_ef     text;
  vec_ver    integer[];
  where_sql  constant text := $w$
      c.embedding IS NOT NULL AND c.embedding_model = $2
      AND ($3 IS NULL OR c.project_id = ANY ($3))
      AND ($4 IS NULL OR c.contract_id = ANY ($4))
      AND ($5 IS NULL OR c.doc_type = ANY ($5))$w$;
BEGIN
  IF p_k IS NULL OR p_k < 1 OR p_k > 100 THEN
    RAISE EXCEPTION 'p_k must be between 1 and 100';
  END IF;
  IF p_method NOT IN ('auto', 'exact', 'index') THEN
    RAISE EXCEPTION 'p_method must be auto, exact or index';
  END IF;
  n_cand := greatest(p_k * 8, 40);

  -- Vector half.
  IF p_embedding IS NOT NULL THEN
    v_method := p_method;
    IF v_method = 'auto' THEN
      EXECUTE 'SELECT count(*) FROM (SELECT 1 FROM api.chunks c WHERE' || where_sql || ' LIMIT $6) s'
        INTO visible USING p_embedding, p_embedding_model, p_project_ids, p_contract_ids, p_doc_types,
                           p_exact_limit + 1;
      v_method := CASE WHEN visible <= p_exact_limit THEN 'exact' ELSE 'index' END;
    END IF;

    IF v_method = 'index' THEN
      old_ef := current_setting('hnsw.ef_search', true);
      SELECT string_to_array(split_part(e.extversion, '-', 1), '.')::integer[] INTO vec_ver
      FROM pg_extension e WHERE e.extname = 'vector';
      IF vec_ver >= ARRAY[0, 8] THEN
        old_iter := current_setting('hnsw.iterative_scan', true);
        PERFORM set_config('hnsw.iterative_scan', 'relaxed_order', true);
        PERFORM set_config('hnsw.ef_search', greatest(n_cand, 40)::text, true);
      ELSE
        PERFORM set_config('hnsw.ef_search', '1000', true);   -- the most pgvector allows
      END IF;
      -- Relaxed order: re-sort the index's rows by their exact distance.
      EXECUTE 'SELECT coalesce(array_agg(chunk_id ORDER BY d, chunk_id), ''{}'') FROM ('
           || ' SELECT c.chunk_id, c.embedding <=> $1 AS d FROM api.chunks c WHERE' || where_sql
           || ' ORDER BY c.embedding <=> $1 LIMIT $6) s'
        INTO v_ids USING p_embedding, p_embedding_model, p_project_ids, p_contract_ids, p_doc_types, n_cand;
      PERFORM set_config('hnsw.ef_search', coalesce(old_ef, '40'), true);
      IF old_iter IS NOT NULL THEN
        PERFORM set_config('hnsw.iterative_scan', old_iter, true);
      END IF;
      IF cardinality(v_ids) < n_cand THEN
        -- Fewer than asked for: either there are no more, or the index
        -- stopped early. The exact search tells them apart.
        v_method := 'index+exact';
      END IF;
    END IF;

    IF v_method IN ('exact', 'index+exact') THEN
      -- "+ 0" keeps the planner off the HNSW index: every row is compared.
      EXECUTE 'SELECT coalesce(array_agg(chunk_id ORDER BY d, chunk_id), ''{}'') FROM ('
           || ' SELECT c.chunk_id, (c.embedding <=> $1) + 0 AS d FROM api.chunks c WHERE' || where_sql
           || ' ORDER BY d, c.chunk_id LIMIT $6) s'
        INTO v_ids USING p_embedding, p_embedding_model, p_project_ids, p_contract_ids, p_doc_types, n_cand;
    END IF;
  END IF;

  -- Keyword half: any of the question's words, ranked by how well they
  -- match (Postgres full text search; ts_rank, not BM25).
  IF p_query IS NOT NULL AND btrim(p_query) <> '' THEN
    tsq := replace(plainto_tsquery('english', p_query)::text, ' & ', ' | ')::tsquery;
    IF numnode(tsq) > 0 THEN
      SELECT coalesce(array_agg(s.chunk_id ORDER BY s.r DESC, s.chunk_id), '{}') INTO k_ids FROM (
        SELECT c.chunk_id, ts_rank(c.tsv, tsq, 1) AS r
        FROM api.chunks c
        WHERE c.tsv @@ tsq
          AND c.embedding_model = p_embedding_model
          AND (p_project_ids IS NULL OR c.project_id = ANY (p_project_ids))
          AND (p_contract_ids IS NULL OR c.contract_id = ANY (p_contract_ids))
          AND (p_doc_types IS NULL OR c.doc_type = ANY (p_doc_types))
        ORDER BY r DESC, c.chunk_id
        LIMIT n_cand) s;
    END IF;
  END IF;

  RETURN QUERY
  WITH v AS (SELECT u.id, u.ord::integer AS r FROM unnest(v_ids) WITH ORDINALITY AS u(id, ord)),
       k AS (SELECT u.id, u.ord::integer AS r FROM unnest(k_ids) WITH ORDINALITY AS u(id, ord)),
       fused AS (
         SELECT coalesce(v.id, k.id) AS id, v.r AS vr, k.r AS kr,
                coalesce(1.0 / (60 + v.r), 0) + coalesce(1.0 / (60 + k.r), 0) AS s
         FROM v FULL JOIN k ON k.id = v.id)
  SELECT c.chunk_id, c.document_id, c.project_id, c.contract_id, c.co_id, c.doc_type, c.kind, c.section_title,
         c.page_start, c.page_end, c.context, c.text, c.source_uri, f.vr, f.kr, f.s::double precision,
         CASE WHEN f.vr IS NULL THEN 'keyword' ELSE v_method END
  FROM fused f
  JOIN api.chunks c ON c.chunk_id = f.id
  ORDER BY f.s DESC, f.vr NULLS LAST, c.chunk_id
  LIMIT p_k;
END
$fn$;

-- Per allowed project: last publish and what still waits. Reads pm.documents
-- as its owner, so FORCEd RLS limits it to app.allowed_projects. A document
-- in review that has no project yet is not counted for any project.
CREATE VIEW api.project_freshness WITH (security_invoker = false) AS
SELECT d.project_id,
       max(d.updated_at) FILTER (WHERE d.status = 'published')                AS last_published_at,
       count(*) FILTER (WHERE d.status = 'published')                         AS published_documents,
       count(*) FILTER (WHERE d.status IN ('in_review', 'pending_link'))      AS documents_waiting,
       count(*) FILTER (WHERE d.status IN ('landed', 'parsed', 'classified', 'matched')) AS documents_in_progress
FROM pm.documents d
WHERE d.project_id IS NOT NULL
GROUP BY d.project_id;

REVOKE ALL ON api.chunks, api.project_freshness FROM PUBLIC;
GRANT SELECT ON api.chunks, api.project_freshness TO pm_chatbot;
REVOKE ALL ON FUNCTION api.search_chunks(text, vector, text, integer, text[], text[], text[], text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.search_chunks(text, vector, text, integer, text[], text[], text[], text, integer)
  TO pm_chatbot;

RESET ROLE;
