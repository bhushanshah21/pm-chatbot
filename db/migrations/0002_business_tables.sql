-- 0002: the nine business tables, shaped by the sample manifest.
--
-- Amounts are numeric(14,2), never floats; credits are stored negative.
-- Every table that holds project data carries project_id, so one row-level
-- security rule (0005) covers all of them. Child tables repeat project_id and
-- point at their parent with a composite foreign key, so a child row can never
-- claim a different project from its parent.

SET ROLE pm_owner;

-- The PM's allowed project list for the current request, set by the backend
-- with set_config('app.allowed_projects', 'PRJ-2401,PRJ-2403', true).
-- Missing or empty setting = no projects: access fails closed.
CREATE FUNCTION pm.allowed_projects() RETURNS text[]
  LANGUAGE sql STABLE PARALLEL SAFE
  SET search_path = pg_catalog
AS $$
  SELECT coalesce(
    string_to_array(nullif(btrim(current_setting('app.allowed_projects', true)), ''), ','),
    '{}'::text[])
$$;

CREATE TABLE pm.projects (
  project_id              text PRIMARY KEY
                          CHECK (project_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]*$'),  -- Simplifier project number; no commas
  name                    text NOT NULL,
  location                text,
  owner                   text,
  owner_rep               text,
  pm_id                   text,
  pm_name                 text,
  superintendent          text,
  budget                  numeric(14,2),
  start_date              date,
  substantial_completion  date,
  delivery_method         text,
  building_type           text,
  description             text,
  document_id             uuid,           -- project summary it came from (FK added in 0003)
  updated_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pm.project_milestones (
  project_id   text NOT NULL REFERENCES pm.projects,
  seq          integer NOT NULL,
  name         text NOT NULL,
  milestone_date date,
  document_id  uuid,
  PRIMARY KEY (project_id, seq)
);

CREATE TABLE pm.budget_lines (
  project_id   text NOT NULL REFERENCES pm.projects,
  line_no      integer NOT NULL,
  cost_code    text,
  description  text NOT NULL,
  budget       numeric(14,2),
  committed    numeric(14,2),
  document_id  uuid,
  PRIMARY KEY (project_id, line_no)
);

-- Vendor master. Simplifier has no vendor list, so this system owns it,
-- seeded from the vendor IDs printed on contracts. Not project-scoped: the
-- RLS policy (0005) shows a vendor only to users who can see one of its
-- contracts.
CREATE TABLE pm.vendors (
  vendor_id       text PRIMARY KEY,
  canonical_name  text NOT NULL,
  aliases         text[] NOT NULL DEFAULT '{}',
  address         text,
  contact         text,
  phone           text,
  email           text,
  license         text,
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pm.contracts (
  contract_id      text PRIMARY KEY,
  project_id       text NOT NULL REFERENCES pm.projects,
  vendor_id        text NOT NULL REFERENCES pm.vendors,
  layout           text NOT NULL CHECK (layout IN ('A', 'B')),   -- A article subcontract, B work order
  scope            text,
  contract_value   numeric(14,2) NOT NULL,
  executed         date,
  start_date       date,
  completion       date,
  payment_terms    text,
  retainage_pct    numeric(5,2) CHECK (retainage_pct BETWEEN 0 AND 100),
  ld_per_day       numeric(14,2),
  notice_days      integer CHECK (notice_days >= 0),
  warranty_months  integer CHECK (warranty_months >= 0),
  document_id      uuid,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (contract_id, project_id)
);
CREATE INDEX contracts_project_idx ON pm.contracts (project_id);
CREATE INDEX contracts_vendor_idx ON pm.contracts (vendor_id);

CREATE TABLE pm.sov_lines (
  contract_id  text NOT NULL,
  project_id   text NOT NULL,
  item         text NOT NULL,
  description  text NOT NULL,
  quantity     numeric(14,3),
  unit         text,
  unit_price   numeric(14,2),
  amount       numeric(14,2) NOT NULL,
  document_id  uuid,
  PRIMARY KEY (contract_id, item),
  FOREIGN KEY (contract_id, project_id) REFERENCES pm.contracts (contract_id, project_id)
);

CREATE TABLE pm.change_orders (
  co_id                   text PRIMARY KEY,
  project_id              text NOT NULL,
  contract_id             text NOT NULL,
  issued                  date,
  reason_category         text,
  title                   text,
  description             text,
  amount                  numeric(14,2) NOT NULL,        -- signed; credits negative
  schedule_days           integer NOT NULL DEFAULT 0,
  status                  text NOT NULL CHECK (status IN ('Pending', 'Approved', 'Rejected')),
  status_date             date,
  decided_by              text,
  rejection_reason        text,
  -- Values printed on the CO. Kept for cross-checking only; current values
  -- are computed in api.contract_summary.
  contract_value_prior    numeric(14,2),
  revised_contract_value  numeric(14,2),
  revised_completion      date,
  document_id             uuid,
  updated_at              timestamptz NOT NULL DEFAULT now(),
  UNIQUE (co_id, project_id),
  -- A change order must belong to a contract in the same project.
  FOREIGN KEY (contract_id, project_id) REFERENCES pm.contracts (contract_id, project_id),
  CHECK (status = 'Pending' OR status_date IS NOT NULL)
);
CREATE INDEX change_orders_contract_idx ON pm.change_orders (contract_id);
CREATE INDEX change_orders_project_idx ON pm.change_orders (project_id);

CREATE TABLE pm.co_line_items (
  co_id        text NOT NULL,
  project_id   text NOT NULL,
  item         integer NOT NULL,
  description  text NOT NULL,
  quantity     numeric(14,3),
  unit         text,
  unit_price   numeric(14,2),
  amount       numeric(14,2) NOT NULL,
  document_id  uuid,
  PRIMARY KEY (co_id, item),
  FOREIGN KEY (co_id, project_id) REFERENCES pm.change_orders (co_id, project_id)
);

-- Every status a change order has had, so figures can be answered for any
-- past date. A CO is Pending from its issue date until a later event.
CREATE TABLE pm.co_status_events (
  event_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  co_id        text NOT NULL,
  project_id   text NOT NULL,
  status       text NOT NULL CHECK (status IN ('Pending', 'Approved', 'Rejected')),
  status_date  date NOT NULL,
  document_id  uuid,
  recorded_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (co_id, status, status_date),
  FOREIGN KEY (co_id, project_id) REFERENCES pm.change_orders (co_id, project_id)
);
CREATE INDEX co_status_events_lookup_idx ON pm.co_status_events (co_id, status_date DESC, event_id DESC);

RESET ROLE;
