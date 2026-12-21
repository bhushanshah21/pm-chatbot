-- 0005: the api schema, the only thing the chatbot role can read.
--
-- Views are owned by pm_owner and run with its rights (security_invoker off),
-- so pm_chatbot needs no grant on any pm table. Because 0004 FORCEs RLS on
-- every pm table, each base-table scan inside these views is still filtered
-- to app.allowed_projects.
--
-- Derived figures are views, not stored copies: contract_summary computes
-- approved and pending change totals and the current value from change_orders.

SET ROLE pm_owner;

CREATE VIEW api.projects WITH (security_invoker = false) AS
SELECT project_id, name, location, owner, owner_rep, pm_id, pm_name, superintendent,
       budget, start_date, substantial_completion, delivery_method, building_type,
       description, document_id
FROM pm.projects;

CREATE VIEW api.project_milestones WITH (security_invoker = false) AS
SELECT project_id, seq, name, milestone_date, document_id FROM pm.project_milestones;

CREATE VIEW api.budget_lines WITH (security_invoker = false) AS
SELECT project_id, line_no, cost_code, description, budget, committed, document_id FROM pm.budget_lines;

CREATE VIEW api.vendors WITH (security_invoker = false) AS
SELECT vendor_id, canonical_name, aliases FROM pm.vendors;

CREATE VIEW api.contracts WITH (security_invoker = false) AS
SELECT c.contract_id, c.project_id, c.vendor_id, v.canonical_name AS vendor_name,
       c.layout, c.scope, c.contract_value, c.executed, c.start_date, c.completion,
       c.payment_terms, c.retainage_pct, c.ld_per_day, c.notice_days, c.warranty_months,
       c.document_id
FROM pm.contracts c
JOIN pm.vendors v USING (vendor_id);

CREATE VIEW api.sov_lines WITH (security_invoker = false) AS
SELECT contract_id, project_id, item, description, quantity, unit, unit_price, amount, document_id
FROM pm.sov_lines;

CREATE VIEW api.change_orders WITH (security_invoker = false) AS
SELECT co_id, project_id, contract_id, issued, reason_category, title, description, amount,
       schedule_days, status, status_date, decided_by, rejection_reason,
       contract_value_prior, revised_contract_value, revised_completion, document_id
FROM pm.change_orders;

CREATE VIEW api.co_line_items WITH (security_invoker = false) AS
SELECT co_id, project_id, item, description, quantity, unit, unit_price, amount, document_id
FROM pm.co_line_items;

CREATE VIEW api.co_status_events WITH (security_invoker = false) AS
SELECT co_id, project_id, status, status_date, document_id FROM pm.co_status_events;

-- Only published documents are citable.
CREATE VIEW api.documents WITH (security_invoker = false) AS
SELECT document_id, project_id, contract_id, co_id, doc_type, layout_variant,
       source_uri, page_count, version, updated_at
FROM pm.documents
WHERE status = 'published';

CREATE VIEW api.chunks WITH (security_invoker = false) AS
SELECT ch.chunk_id, ch.document_id, ch.project_id, ch.doc_type, ch.section_title,
       ch.page_start, ch.page_end, ch.text, ch.tsv, ch.embedding, ch.embedding_model
FROM pm.chunks ch
JOIN pm.documents d ON d.document_id = ch.document_id AND d.status = 'published';

CREATE VIEW api.field_provenance WITH (security_invoker = false) AS
SELECT project_id, table_name, row_key, column_name, document_id, page, quoted_span, confidence
FROM pm.field_provenance;

-- Current figures per contract. Pending and rejected changes never count
-- toward the current value; completion moves by approved extension days.
CREATE VIEW api.contract_summary WITH (security_invoker = false) AS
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
GROUP BY c.contract_id, v.canonical_name;

-- Figures per contract as they stood at the end of a given date. A change
-- order's status on that date is its latest status event on or before it;
-- a CO with no event yet (not issued) does not count.
CREATE FUNCTION api.contract_summary_as_of(p_as_of date)
RETURNS TABLE (
  contract_id            text,
  project_id             text,
  vendor_id              text,
  vendor_name            text,
  as_of                  date,
  original_value         numeric(14,2),
  approved_change_total  numeric(14,2),
  pending_change_total   numeric(14,2),
  contract_value         numeric(14,2),
  original_completion    date,
  completion             date,
  document_id            uuid
)
LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog
AS $$
  WITH status_on_date AS (
    SELECT DISTINCT ON (e.co_id) e.co_id, e.status
    FROM api.co_status_events e
    WHERE e.status_date <= p_as_of
    ORDER BY e.co_id, e.status_date DESC,
             -- same-day tie: a decision outranks the pending entry
             CASE e.status WHEN 'Pending' THEN 1 ELSE 0 END
  )
  SELECT c.contract_id, c.project_id, c.vendor_id, c.vendor_name, p_as_of,
         c.contract_value,
         coalesce(sum(co.amount) FILTER (WHERE s.status = 'Approved'), 0)::numeric(14,2),
         coalesce(sum(co.amount) FILTER (WHERE s.status = 'Pending'), 0)::numeric(14,2),
         (c.contract_value + coalesce(sum(co.amount) FILTER (WHERE s.status = 'Approved'), 0))::numeric(14,2),
         c.completion,
         c.completion + coalesce(sum(co.schedule_days) FILTER (WHERE s.status = 'Approved'), 0)::integer,
         c.document_id
  FROM api.contracts c
  LEFT JOIN api.change_orders co ON co.contract_id = c.contract_id
  LEFT JOIN status_on_date s ON s.co_id = co.co_id
  GROUP BY c.contract_id, c.project_id, c.vendor_id, c.vendor_name, c.contract_value,
           c.completion, c.document_id
$$;

REVOKE ALL ON ALL TABLES IN SCHEMA api FROM PUBLIC;
GRANT SELECT ON ALL TABLES IN SCHEMA api TO pm_chatbot;
REVOKE ALL ON FUNCTION api.contract_summary_as_of(date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.contract_summary_as_of(date) TO pm_chatbot;

RESET ROLE;
