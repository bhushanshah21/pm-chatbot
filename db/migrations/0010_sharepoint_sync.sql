-- 0010: step 8 (SharePoint sync and ops).
--
-- 1. Document status 'deleted' and deleted_at. When a file is deleted in
--    SharePoint its data leaves the chatbot at once; the raw copy in Blob
--    Storage and the pipeline history stay for audit.
-- 2. The api business views only show rows whose source document is
--    published. Until now only api.documents and api.chunks checked that,
--    which was enough while every business row came from a publish. Now a
--    published document can be deleted, moved to another project folder
--    (back to review) or replaced by a new version, and its rows must
--    disappear with it. Rows with no document (a project known only from the
--    project list) stay visible. Same columns, same grants.
-- 3. A new version of a document that is published marks the version it
--    replaces as superseded (trigger), so the old one stops counting in
--    freshness and history keeps both.
-- 4. Schema ops, for the pipeline only (no chatbot grant at all):
--      ops.source_items    every file and folder in the SharePoint library,
--                          keyed on the Graph item ID, with its parent and
--                          name. Graph's delta query does not return paths,
--                          and renaming a folder returns only the folder, so
--                          paths are rebuilt from the tree.
--      ops.sync_state      per library: delta link, subscription, last sweep,
--                          last Graph error.
--      ops.sync_events     what changed and when (added, renamed, moved,
--                          content_changed, deleted, restored, ...).
--      ops.backfill_batches one row per batch of the backfill runner.
--    and views for the ops dashboard and alerts.

-- Created by the admin running migrations, like pm and api in 0001.
CREATE SCHEMA IF NOT EXISTS ops AUTHORIZATION pm_owner;
REVOKE ALL ON SCHEMA ops FROM PUBLIC;
GRANT USAGE ON SCHEMA ops TO pm_pipeline;

SET ROLE pm_owner;

-- 1 -------------------------------------------------------------------------

ALTER TABLE pm.documents DROP CONSTRAINT documents_status_check;
ALTER TABLE pm.documents ADD CONSTRAINT documents_status_check CHECK (status IN (
  'landed', 'parsed', 'classified', 'matched', 'pending_link',
  'in_review', 'published', 'superseded', 'failed',
  'quarantined', 'out_of_scope', 'rejected', 'deleted'));
ALTER TABLE pm.documents ADD COLUMN sharepoint_drive_id text;
ALTER TABLE pm.documents ADD COLUMN deleted_at timestamptz;
CREATE INDEX documents_sharepoint_item_idx ON pm.documents (sharepoint_drive_id, sharepoint_item_id);

-- 2 -------------------------------------------------------------------------

CREATE OR REPLACE VIEW api.projects WITH (security_invoker = false) AS
SELECT project_id, name, location, owner, owner_rep, pm_id, pm_name, superintendent,
       budget, start_date, substantial_completion, delivery_method, building_type,
       description, document_id
FROM pm.projects x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.project_milestones WITH (security_invoker = false) AS
SELECT project_id, seq, name, milestone_date, document_id FROM pm.project_milestones x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.budget_lines WITH (security_invoker = false) AS
SELECT project_id, line_no, cost_code, description, budget, committed, document_id FROM pm.budget_lines x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.contracts WITH (security_invoker = false) AS
SELECT c.contract_id, c.project_id, c.vendor_id, v.canonical_name AS vendor_name,
       c.layout, c.scope, c.contract_value, c.executed, c.start_date, c.completion,
       c.payment_terms, c.retainage_pct, c.ld_per_day, c.notice_days, c.warranty_months,
       c.document_id
FROM pm.contracts c
JOIN pm.vendors v USING (vendor_id)
WHERE c.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = c.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.sov_lines WITH (security_invoker = false) AS
SELECT contract_id, project_id, item, description, quantity, unit, unit_price, amount, document_id
FROM pm.sov_lines x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.change_orders WITH (security_invoker = false) AS
SELECT co_id, project_id, contract_id, issued, reason_category, title, description, amount,
       schedule_days, status, status_date, decided_by, rejection_reason,
       contract_value_prior, revised_contract_value, revised_completion, document_id
FROM pm.change_orders x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.co_line_items WITH (security_invoker = false) AS
SELECT co_id, project_id, item, description, quantity, unit, unit_price, amount, document_id
FROM pm.co_line_items x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.co_status_events WITH (security_invoker = false) AS
SELECT co_id, project_id, status, status_date, document_id FROM pm.co_status_events x
WHERE x.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

CREATE OR REPLACE VIEW api.field_provenance WITH (security_invoker = false) AS
SELECT project_id, table_name, row_key, column_name, document_id, page, quoted_span, confidence
FROM pm.field_provenance x
WHERE EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = x.document_id AND d.status = 'published');

-- A contract whose document is gone drops out; so does a change order whose
-- document is gone, from the totals of a contract that is still there.
CREATE OR REPLACE VIEW api.contract_summary WITH (security_invoker = false) AS
SELECT c.contract_id, c.project_id, c.vendor_id, v.canonical_name AS vendor_name,
       c.contract_value                                          AS original_value,
       coalesce(sum(co.amount) FILTER (WHERE co.status = 'Approved'), 0)::numeric(14,2) AS approved_change_total,
       coalesce(sum(co.amount) FILTER (WHERE co.status = 'Pending'), 0)::numeric(14,2)  AS pending_change_total,
       (c.contract_value
         + coalesce(sum(co.amount) FILTER (WHERE co.status = 'Approved'), 0))::numeric(14,2) AS current_contract_value,
       c.completion                                              AS original_completion,
       (c.completion
         + coalesce(sum(co.schedule_days) FILTER (WHERE co.status = 'Approved'), 0)::integer) AS current_completion,
       count(co.co_id) FILTER (WHERE co.status = 'Approved')     AS approved_co_count,
       count(co.co_id) FILTER (WHERE co.status = 'Pending')      AS pending_co_count,
       c.document_id
FROM pm.contracts c
JOIN pm.vendors v USING (vendor_id)
LEFT JOIN pm.change_orders co ON co.contract_id = c.contract_id
  AND (co.document_id IS NULL
       OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = co.document_id AND d.status = 'published'))
WHERE c.document_id IS NULL
   OR EXISTS (SELECT 1 FROM pm.documents d WHERE d.document_id = c.document_id AND d.status = 'published')
GROUP BY c.contract_id, v.canonical_name;

-- 3 -------------------------------------------------------------------------

CREATE FUNCTION pm.supersede_previous_version() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  UPDATE pm.documents SET status = 'superseded', updated_at = now()
  WHERE document_id = NEW.supersedes_id AND status = 'published';
  RETURN NEW;
END
$$;

CREATE TRIGGER documents_supersede_on_publish
  AFTER INSERT OR UPDATE OF status ON pm.documents
  FOR EACH ROW
  WHEN (NEW.status = 'published' AND NEW.supersedes_id IS NOT NULL)
  EXECUTE FUNCTION pm.supersede_previous_version();

-- 4 -------------------------------------------------------------------------

CREATE TABLE ops.source_items (
  drive_id        text NOT NULL,
  item_id         text NOT NULL,
  parent_id       text,                    -- NULL for the library root
  name            text NOT NULL,
  is_folder       boolean NOT NULL DEFAULT false,
  path            text,                    -- relative to the library root, rebuilt from the tree
  size_bytes      bigint,
  etag            text,
  ctag            text,                    -- changes when the content changes, not on rename
  quick_xor_hash  text,
  modified_at     timestamptz,             -- lastModifiedDateTime from Graph
  state           text NOT NULL DEFAULT 'active' CHECK (state IN (
                    'active',              -- landed (or a folder)
                    'settling',            -- new or changed content, waiting to be unchanged for the settle time
                    'ignored',             -- not a PDF
                    'duplicate',           -- same bytes as a file already landed
                    'quarantined',         -- could not be read as a PDF; retried on its next change
                    'deleted')),
  document_id     uuid REFERENCES pm.documents,   -- current version
  changed_at      timestamptz NOT NULL DEFAULT now(),   -- when we last saw new content or a new place
  first_seen_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at    timestamptz NOT NULL DEFAULT now(),
  deleted_at      timestamptz,
  error           text,
  PRIMARY KEY (drive_id, item_id)
);
CREATE INDEX source_items_parent_idx ON ops.source_items (drive_id, parent_id);
CREATE INDEX source_items_state_idx ON ops.source_items (state, changed_at);
CREATE INDEX source_items_document_idx ON ops.source_items (document_id);

CREATE TABLE ops.sync_state (
  drive_id                text PRIMARY KEY,
  site_id                 text,
  delta_link              text,
  last_delta_at           timestamptz,
  last_full_sweep_at      timestamptz,
  subscription_id         text,
  subscription_expires_at timestamptz,
  pending_since           timestamptz,     -- a notification came in and no delta run has followed yet
  last_error              text,
  last_error_at           timestamptz,
  last_error_kind         text CHECK (last_error_kind IN ('auth', 'throttled', 'transient', 'other')),
  consecutive_failures    integer NOT NULL DEFAULT 0
);

CREATE TABLE ops.sync_events (
  event_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  drive_id     text NOT NULL,
  item_id      text NOT NULL,
  kind         text NOT NULL CHECK (kind IN (
                 'seen', 'added', 'landed', 'renamed', 'moved', 'content_changed', 'deleted',
                 'restored', 'duplicate', 'quarantined', 'ignored', 'folder_renamed')),
  old_path     text,
  new_path     text,
  document_id  uuid,
  detail       jsonb,
  at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sync_events_item_idx ON ops.sync_events (drive_id, item_id, event_id);
CREATE INDEX sync_events_at_idx ON ops.sync_events (at);

CREATE TABLE ops.backfill_batches (
  batch_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  backfill      text NOT NULL,               -- name of the backfill run
  batch_no      integer NOT NULL,
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz,
  files         integer NOT NULL DEFAULT 0,
  landed        integer NOT NULL DEFAULT 0,
  skipped       integer NOT NULL DEFAULT 0,  -- already done in an earlier run
  by_status     jsonb NOT NULL DEFAULT '{}'::jsonb,
  review_rate   numeric(5,4),
  cost_usd      numeric(10,4),
  stopped_reason text,
  UNIQUE (backfill, batch_no)
);

-- Dashboard views. They read pm.documents and pm.ingest_runs, whose pipeline
-- policy lets pm_pipeline see every row; they run as the caller.

CREATE VIEW ops.document_status WITH (security_invoker = true) AS
SELECT status, count(*) AS documents, min(updated_at) AS oldest_change, max(updated_at) AS newest_change
FROM pm.documents GROUP BY status;

-- Documents sitting between stages: queue depth and age per stage. In Azure
-- the Service Bus queue metrics show the same from the queue side.
CREATE VIEW ops.stage_backlog WITH (security_invoker = true) AS
SELECT CASE status WHEN 'landed' THEN 'text_layout' WHEN 'parsed' THEN 'classify'
                   WHEN 'classified' THEN 'match' WHEN 'matched' THEN 'field_extract'
                   WHEN 'pending_link' THEN 'match' END AS next_stage,
       count(*) AS documents,
       min(updated_at) AS oldest
FROM pm.documents
WHERE status IN ('landed', 'parsed', 'classified', 'matched', 'pending_link')
GROUP BY 1;

-- Weekdays between two times, counted in whole days (holidays not known).
CREATE FUNCTION ops.business_days_between(p_from timestamptz, p_to timestamptz) RETURNS integer
LANGUAGE sql STABLE AS $$
  SELECT count(*)::integer
  FROM generate_series(p_from::date + 1, p_to::date, interval '1 day') g(d)
  WHERE extract(isodow FROM g.d) < 6
$$;

CREATE VIEW ops.review_backlog WITH (security_invoker = true) AS
SELECT d.document_id, d.source_uri, d.status, d.project_id, d.doc_type, d.updated_at AS waiting_since,
       ops.business_days_between(d.updated_at, now()) AS business_days_waiting
FROM pm.documents d
WHERE d.status IN ('in_review', 'pending_link');

CREATE VIEW ops.failures WITH (security_invoker = true) AS
SELECT d.document_id, d.source_uri, d.status, d.updated_at, r.stage, r.error
FROM pm.documents d
LEFT JOIN LATERAL (
  SELECT stage, error FROM pm.ingest_runs
  WHERE document_id = d.document_id AND outcome = 'failed'
  ORDER BY run_id DESC LIMIT 1
) r ON true
WHERE d.status IN ('failed', 'quarantined');

CREATE VIEW ops.stage_runs_24h WITH (security_invoker = true) AS
SELECT stage, outcome, count(*) AS runs, coalesce(sum(cost_usd), 0)::numeric(10,4) AS cost_usd,
       avg(extract(epoch FROM finished_at - started_at))::numeric(10,2) AS avg_seconds
FROM pm.ingest_runs
WHERE started_at > now() - interval '24 hours'
GROUP BY stage, outcome;

REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON ops.source_items, ops.sync_state, ops.backfill_batches TO pm_pipeline;
GRANT SELECT, INSERT ON ops.sync_events TO pm_pipeline;
GRANT SELECT ON ops.document_status, ops.stage_backlog, ops.review_backlog, ops.failures, ops.stage_runs_24h
  TO pm_pipeline;
REVOKE ALL ON FUNCTION ops.business_days_between(timestamptz, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops.business_days_between(timestamptz, timestamptz) TO pm_pipeline;

RESET ROLE;
