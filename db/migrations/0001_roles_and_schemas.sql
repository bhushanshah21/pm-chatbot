-- 0001: extensions, group roles and schemas.
--
-- Run by the migration runner as the database admin (on Azure, the Entra admin
-- of the Flexible Server). Group roles are NOLOGIN; login users for each
-- service are created outside migrations and granted one of these roles.
--
--   pm_owner     owns every table, view and function. Tables FORCE row-level
--                security, so even the owner only sees the projects in
--                app.allowed_projects. Nobody logs in as pm_owner.
--   pm_pipeline  ingestion workers: read and write the pm tables.
--   pm_chatbot   chatbot backend: SELECT on api views and EXECUTE on api
--                functions only. No grant on any pm table.
--   pm_access    Simplifier access service: reads and writes access_snapshots.

CREATE EXTENSION IF NOT EXISTS vector;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pm_owner') THEN
    CREATE ROLE pm_owner NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pm_pipeline') THEN
    CREATE ROLE pm_pipeline NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pm_chatbot') THEN
    CREATE ROLE pm_chatbot NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pm_access') THEN
    CREATE ROLE pm_access NOLOGIN;
  END IF;
END
$$;

-- The admin running migrations must be able to SET ROLE pm_owner so that
-- later migrations create objects owned by it.
DO $$
BEGIN
  IF NOT pg_has_role(current_user, 'pm_owner', 'SET') THEN
    EXECUTE format('GRANT pm_owner TO %I', current_user);
  END IF;
END
$$;

-- Nobody but the owner creates objects in public.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA IF NOT EXISTS pm AUTHORIZATION pm_owner;   -- tables
CREATE SCHEMA IF NOT EXISTS api AUTHORIZATION pm_owner;  -- what the chatbot may read

REVOKE ALL ON SCHEMA pm FROM PUBLIC;
REVOKE ALL ON SCHEMA api FROM PUBLIC;
GRANT USAGE ON SCHEMA pm TO pm_pipeline, pm_access;
GRANT USAGE ON SCHEMA api TO pm_chatbot;
