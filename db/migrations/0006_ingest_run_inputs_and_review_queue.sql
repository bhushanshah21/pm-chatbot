-- 0006: step 2 (read, sort and match).
--
-- 1. Stage runs get an input key. Classify and match depend on the file's
--    path as well as its bytes, and the design reruns matching when a file
--    moves to another folder. The "done once" rule is now per document,
--    stage, stage version and inputs, so a moved file can be matched again
--    while a redelivered message for the same inputs is still a no-op.
-- 2. pm.review_queue lists what waits for a person (in_review) or for a
--    contract (pending_link), with the reasons and candidate projects from
--    the latest match run. It runs as the caller (security_invoker), so only
--    the pipeline role, which may see unmatched documents, can read it; the
--    chatbot has no grant on it at all.

SET ROLE pm_owner;

ALTER TABLE pm.ingest_runs ADD COLUMN input_key text NOT NULL DEFAULT '';

DROP INDEX pm.ingest_runs_done_once;
CREATE UNIQUE INDEX ingest_runs_done_once
  ON pm.ingest_runs (document_id, stage, stage_version, input_key) WHERE outcome = 'succeeded';
CREATE INDEX ingest_runs_document_stage_idx ON pm.ingest_runs (document_id, stage, run_id DESC);

CREATE VIEW pm.review_queue WITH (security_invoker = true) AS
SELECT d.document_id,
       d.source_uri,
       d.doc_type,
       d.status,
       d.contract_id,
       d.co_id,
       d.updated_at,
       r.output -> 'document_reasons' AS reasons,
       r.output -> 'candidates'       AS candidates
FROM pm.documents d
LEFT JOIN LATERAL (
  SELECT output FROM pm.ingest_runs
  WHERE document_id = d.document_id AND stage = 'match'
  ORDER BY run_id DESC LIMIT 1
) r ON true
WHERE d.status IN ('in_review', 'pending_link');

REVOKE ALL ON pm.review_queue FROM PUBLIC;
GRANT SELECT ON pm.review_queue TO pm_pipeline;

RESET ROLE;
