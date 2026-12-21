-- 0008: step 4 (review screen).
--
-- 1. pm_review: the review screen's database role. It works the queue for
--    every project (the PM Controls Manager role is not project-scoped), so
--    it gets the pipeline's rights (reading unmatched documents, publishing
--    rows) through membership in pm_pipeline, plus the review tables below.
--    Who may use the screen is decided by the app against Simplifier's PM
--    Controls Manager role; the database only knows the screen's login.
-- 2. Document status 'rejected': a reviewer decided the file should not be
--    published. Like published and out_of_scope, ingestion never touches it
--    again.
-- 3. pm.review_actions: the audit trail. One row per reviewer action (a
--    corrected value, a new project or contract, an approval, a publish, a
--    rejection) with who, when, the old and the new value. Append-only: no
--    role is granted UPDATE or DELETE, and a trigger refuses them even for
--    the owner. The pipeline may read it: a document a reviewer has acted on
--    is held for the reviewer and not re-run automatically.
-- 4. pm.review_corrections: the reviewer's current value for each corrected
--    field or table cell of a document, applied over the model's answer.
-- 5. pm.ground_truth: when a reviewed document is published, the whole
--    answer as published, in the same shape as the model's answer and the
--    recorded test answers. These are the labeled examples for the evals.
--
-- None of these tables has a reader policy, and pm_chatbot has no grant on
-- them, so nothing about a document in review reaches the chatbot.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pm_review') THEN
    CREATE ROLE pm_review NOLOGIN;
  END IF;
END
$$;
GRANT pm_pipeline TO pm_review;

SET ROLE pm_owner;

ALTER TABLE pm.documents DROP CONSTRAINT documents_status_check;
ALTER TABLE pm.documents ADD CONSTRAINT documents_status_check CHECK (status IN (
  'landed', 'parsed', 'classified', 'matched', 'pending_link',
  'in_review', 'published', 'superseded', 'failed',
  'quarantined', 'out_of_scope', 'rejected'));

CREATE TABLE pm.review_actions (
  action_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id  uuid NOT NULL REFERENCES pm.documents,
  actor        text NOT NULL CHECK (actor <> ''),
  actor_role   text NOT NULL,
  action       text NOT NULL CHECK (action IN ('correct', 'reassign', 'approve', 'publish', 'reject')),
  target       text,           -- field path ('contract_value', 'lines/3/amount') or 'match'
  old_value    jsonb,
  new_value    jsonb,
  note         text,
  at           timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX review_actions_document_idx ON pm.review_actions (document_id, action_id);

CREATE FUNCTION pm.review_actions_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'pm.review_actions is an audit trail: rows can be added, never changed or removed';
END
$$;
CREATE TRIGGER review_actions_no_update BEFORE UPDATE OR DELETE ON pm.review_actions
  FOR EACH ROW EXECUTE FUNCTION pm.review_actions_append_only();
CREATE TRIGGER review_actions_no_truncate BEFORE TRUNCATE ON pm.review_actions
  FOR EACH STATEMENT EXECUTE FUNCTION pm.review_actions_append_only();

CREATE TABLE pm.review_corrections (
  document_id   uuid NOT NULL REFERENCES pm.documents,
  path          text NOT NULL,      -- 'contract_value', or '<table>/<row>/<column>'
  model_value   jsonb,              -- what the model answered, for the evals
  value         jsonb NOT NULL,     -- {value, page, quote} for a field, the cell text for a table cell
  corrected_by  text NOT NULL,
  corrected_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
  action_id     bigint NOT NULL REFERENCES pm.review_actions,
  PRIMARY KEY (document_id, path)
);

CREATE TABLE pm.ground_truth (
  document_id      uuid PRIMARY KEY REFERENCES pm.documents,
  sha256           char(64) NOT NULL,
  source_uri       text NOT NULL,
  doc_type         text NOT NULL,
  output           jsonb NOT NULL,       -- the published answer, in the schema's shape
  corrected_paths  text[] NOT NULL,      -- what a reviewer changed; the rest the model got right
  reviewed_by      text[] NOT NULL,
  reviewed_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['review_actions', 'review_corrections', 'ground_truth']
  LOOP
    EXECUTE format('ALTER TABLE pm.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE pm.%I FORCE ROW LEVEL SECURITY', t);
  END LOOP;
END
$$;
CREATE POLICY review_actions_read ON pm.review_actions FOR SELECT TO pm_review USING (true);
CREATE POLICY review_actions_add ON pm.review_actions FOR INSERT TO pm_review WITH CHECK (true);
CREATE POLICY review_actions_pipeline_read ON pm.review_actions FOR SELECT TO pm_pipeline USING (true);
CREATE POLICY review_corrections_review ON pm.review_corrections FOR ALL TO pm_review USING (true) WITH CHECK (true);
CREATE POLICY ground_truth_review ON pm.ground_truth FOR ALL TO pm_review USING (true) WITH CHECK (true);

REVOKE ALL ON pm.review_actions, pm.review_corrections, pm.ground_truth FROM PUBLIC;
GRANT SELECT, INSERT ON pm.review_actions TO pm_review;
GRANT SELECT ON pm.review_actions TO pm_pipeline;
GRANT SELECT, INSERT, UPDATE, DELETE ON pm.review_corrections TO pm_review;
GRANT SELECT, INSERT, UPDATE ON pm.ground_truth TO pm_review;
GRANT SELECT ON pm.review_queue TO pm_review;
REVOKE ALL ON FUNCTION pm.review_actions_append_only() FROM PUBLIC;

RESET ROLE;
