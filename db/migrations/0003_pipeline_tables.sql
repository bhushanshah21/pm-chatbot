-- 0003: pipeline tables (documents, ingest_runs, chunks, field_provenance)
-- and access_snapshots for the Simplifier access service.

SET ROLE pm_owner;

CREATE TABLE pm.documents (
  document_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  sha256              char(64) NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  source_uri          text NOT NULL,              -- SharePoint path, or sample path in tests
  sharepoint_item_id  text,
  blob_uri            text,                       -- immutable copy in Blob Storage
  size_bytes          bigint,
  page_count          integer,
  version             integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  supersedes_id       uuid REFERENCES pm.documents,
  doc_type            text CHECK (doc_type IN ('project_summary', 'subcontract', 'work_order', 'change_order', 'other')),
  layout_variant      text,
  -- NULL until project matching confirms it. RLS hides NULL-project rows
  -- from every reader, so an unmatched document is never searchable.
  project_id          text REFERENCES pm.projects,
  contract_id         text,
  co_id               text,
  status              text NOT NULL DEFAULT 'landed' CHECK (status IN (
                        'landed', 'parsed', 'classified', 'matched', 'pending_link',
                        'in_review', 'published', 'superseded', 'failed',
                        'quarantined', 'out_of_scope')),
  match_method        text CHECK (match_method IN ('path', 'text_ids', 'fuzzy', 'reviewer', 'ground_truth')),
  confidence          numeric(4,3) CHECK (confidence BETWEEN 0 AND 1),
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (document_id, project_id),
  CHECK (status NOT IN ('published', 'matched', 'pending_link') OR project_id IS NOT NULL)
);
CREATE INDEX documents_project_idx ON pm.documents (project_id);
CREATE INDEX documents_source_idx ON pm.documents (source_uri);

-- One row per stage attempt. A succeeded row for (document, stage,
-- stage_version) makes a redelivered message a no-op.
CREATE TABLE pm.ingest_runs (
  run_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id     uuid NOT NULL REFERENCES pm.documents,
  stage           text NOT NULL CHECK (stage IN (
                    'land', 'text_layout', 'classify', 'match', 'table_parse',
                    'field_extract', 'validate', 'publish', 'chunk_embed')),
  stage_version   text NOT NULL,
  prompt_version  text,
  model           text,
  started_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz,
  outcome         text NOT NULL DEFAULT 'running' CHECK (outcome IN ('running', 'succeeded', 'failed', 'review', 'skipped')),
  error           text,
  output          jsonb,          -- raw extraction JSON kept per run
  cost_usd        numeric(10,4)
);
CREATE UNIQUE INDEX ingest_runs_done_once
  ON pm.ingest_runs (document_id, stage, stage_version) WHERE outcome = 'succeeded';

-- Text chunks with embeddings. vector(1536) fits Azure OpenAI
-- text-embedding-3-small; change with a migration if the model changes.
CREATE TABLE pm.chunks (
  chunk_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id      uuid NOT NULL,
  project_id       text NOT NULL,
  doc_type         text,
  section_title    text,
  page_start       integer NOT NULL,
  page_end         integer NOT NULL,
  text             text NOT NULL,
  tsv              tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(section_title, '') || ' ' || text)) STORED,
  embedding        vector(1536),
  embedding_model  text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  CHECK (page_end >= page_start),
  -- A chunk can only exist for a document matched to the same project.
  FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id)
);
CREATE INDEX chunks_project_idx ON pm.chunks (project_id);
CREATE INDEX chunks_tsv_idx ON pm.chunks USING gin (tsv);
CREATE INDEX chunks_embedding_idx ON pm.chunks USING hnsw (embedding vector_cosine_ops);

-- Where every extracted value came from, so the bot can cite a page.
CREATE TABLE pm.field_provenance (
  provenance_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  project_id     text NOT NULL REFERENCES pm.projects,
  table_name     text NOT NULL,
  row_key        text NOT NULL,
  column_name    text NOT NULL,
  document_id    uuid NOT NULL,
  page           integer,
  quoted_span    text,
  confidence     numeric(4,3) CHECK (confidence BETWEEN 0 AND 1),
  run_id         bigint REFERENCES pm.ingest_runs,
  UNIQUE (table_name, row_key, column_name, document_id),
  FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id)
);

-- Last good project list per user from Simplifier, used when Simplifier is
-- down. The access service refuses lists older than 8 hours (component 11).
CREATE TABLE pm.access_snapshots (
  user_id      text NOT NULL,
  project_ids  text[] NOT NULL,
  fetched_at   timestamptz NOT NULL DEFAULT now(),
  source       text NOT NULL DEFAULT 'simplifier' CHECK (source IN ('simplifier', 'sample')),
  PRIMARY KEY (user_id, fetched_at)
);

-- Business rows point back to the document they came from, and that document
-- must be matched to the same project.
ALTER TABLE pm.projects           ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.project_milestones ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.budget_lines       ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.contracts          ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.sov_lines          ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.change_orders      ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.co_line_items      ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);
ALTER TABLE pm.co_status_events   ADD FOREIGN KEY (document_id, project_id) REFERENCES pm.documents (document_id, project_id);

RESET ROLE;
