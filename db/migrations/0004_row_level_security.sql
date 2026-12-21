-- 0004: row-level security and table grants.
--
-- Every table with project_id gets the same read rule:
--     project_id = ANY (pm.allowed_projects())
-- RLS is FORCEd, so it binds the table owner too. That matters because the
-- api views (0005) run as their owner, pm_owner: whatever path a read takes,
-- it lands on this filter. The LLM never writes it, so it cannot drop it.
--
-- The pipeline writes with a separate permissive policy; it never answers
-- questions, and its login is never given to the chatbot.

SET ROLE pm_owner;

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'projects', 'project_milestones', 'budget_lines', 'contracts', 'sov_lines',
    'change_orders', 'co_line_items', 'co_status_events',
    'documents', 'chunks', 'field_provenance']
  LOOP
    EXECUTE format('ALTER TABLE pm.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE pm.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY %I ON pm.%I FOR SELECT TO PUBLIC USING (project_id = ANY (pm.allowed_projects()))',
      t || '_allowed_projects', t);
    EXECUTE format(
      'CREATE POLICY %I ON pm.%I FOR ALL TO pm_pipeline USING (true) WITH CHECK (true)',
      t || '_pipeline', t);
  END LOOP;
END
$$;

-- Vendors are shared across projects. A reader sees a vendor only if one of
-- its contracts is on an allowed project, so a PM cannot learn who works on
-- projects they can't see.
ALTER TABLE pm.vendors ENABLE ROW LEVEL SECURITY;
ALTER TABLE pm.vendors FORCE ROW LEVEL SECURITY;
CREATE POLICY vendors_allowed_projects ON pm.vendors FOR SELECT TO PUBLIC
  USING (EXISTS (
    SELECT 1 FROM pm.contracts c
    WHERE c.vendor_id = vendors.vendor_id
      AND c.project_id = ANY (pm.allowed_projects())));
CREATE POLICY vendors_pipeline ON pm.vendors FOR ALL TO pm_pipeline USING (true) WITH CHECK (true);

-- Pipeline bookkeeping: no reader policy at all.
ALTER TABLE pm.ingest_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE pm.ingest_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY ingest_runs_pipeline ON pm.ingest_runs FOR ALL TO pm_pipeline USING (true) WITH CHECK (true);

-- Access snapshots belong to the access service alone.
ALTER TABLE pm.access_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE pm.access_snapshots FORCE ROW LEVEL SECURITY;
CREATE POLICY access_snapshots_service ON pm.access_snapshots FOR ALL TO pm_access USING (true) WITH CHECK (true);

-- Table grants. pm_chatbot gets none: it reads the api schema only.
REVOKE ALL ON ALL TABLES IN SCHEMA pm FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON
  pm.projects, pm.project_milestones, pm.budget_lines, pm.vendors, pm.contracts,
  pm.sov_lines, pm.change_orders, pm.co_line_items, pm.co_status_events,
  pm.documents, pm.ingest_runs, pm.chunks, pm.field_provenance
  TO pm_pipeline;
GRANT SELECT, INSERT, DELETE ON pm.access_snapshots TO pm_access;

-- Postgres checks EXECUTE on functions in a policy against the user running
-- the query, even through a view, so every service role needs it. It only
-- reads the caller's own setting, so it grants nothing by itself.
REVOKE ALL ON FUNCTION pm.allowed_projects() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pm.allowed_projects() TO pm_pipeline, pm_access, pm_chatbot;

RESET ROLE;
