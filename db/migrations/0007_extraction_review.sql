-- 0007: step 3 (extract, check and publish).
--
-- The review queue now shows why a document waits whichever stage sent it
-- there: the reasons of its latest run that ended in review (match in step 2,
-- validate in step 3), with the failed checks and, for matching, the
-- candidate projects. A document that failed extraction keeps its project
-- (the match was confirmed), so a reviewer sees where it belongs; nothing
-- about it is readable by the chatbot, because only published documents and
-- the business rows written on publishing are in the api views.

SET ROLE pm_owner;

DROP VIEW pm.review_queue;

CREATE VIEW pm.review_queue WITH (security_invoker = true) AS
SELECT d.document_id,
       d.source_uri,
       d.doc_type,
       d.status,
       d.project_id,
       d.contract_id,
       d.co_id,
       d.confidence,
       d.updated_at,
       r.stage                              AS review_stage,
       r.output -> 'document_reasons'       AS reasons,
       r.output -> 'candidates'             AS candidates,
       r.output -> 'checks'                 AS checks
FROM pm.documents d
LEFT JOIN LATERAL (
  SELECT stage, output FROM pm.ingest_runs
  WHERE document_id = d.document_id AND outcome IN ('review', 'skipped', 'failed')
  ORDER BY run_id DESC LIMIT 1
) r ON true
WHERE d.status IN ('in_review', 'pending_link');

REVOKE ALL ON pm.review_queue FROM PUBLIC;
GRANT SELECT ON pm.review_queue TO pm_pipeline;

RESET ROLE;
