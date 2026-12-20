# PM advisor

A chatbot that answers project managers' questions about their project,
contract and change order PDFs, with every figure cited and every answer
limited to the projects Simplifier says the PM can see.

The design is in the Claude Doc *PM Advisor: document ingestion design*. This
repository follows its build plan; **step 1, Foundation**, is what is here.

## Step 1: Foundation

Done when the database itself blocks every PM from projects outside their
access list. It does: the access suite runs 284 checks across 4 users and 5
projects with zero leaks.

| Part | Where |
|---|---|
| Azure infrastructure as code (not yet deployed) | `infra/` |
| Database schema, row-level security, views | `db/migrations/` |
| Migration runner | `src/pm_advisor/db/migrate.py` |
| Per-request access scope | `src/pm_advisor/db/session.py` |
| Sample ground-truth loader | `src/pm_advisor/seed/load_manifest.py` |
| Eval harness (access suite now; scorers for later steps) | `src/pm_advisor/evals/` |
| Tests | `tests/` |
| Sample data: 39 fictional PDFs and their ground truth | `testdata/sample-pdfs/` |

Everything in `testdata/` is made up for testing. Real documents never go in
this repository.

## How access works

```
PM question ──► backend gets allowed projects from Simplifier (component 11)
           ──► BEGIN; set_config('app.allowed_projects', 'PRJ-2401,PRJ-2403', true)
           ──► queries on api.* views and functions
           ──► COMMIT  (setting is gone; the pooled connection is clean)
```

- Every table with project data has `project_id`, and row-level security on
  it: `project_id = ANY (pm.allowed_projects())`. RLS is forced, so it binds
  the table owner too.
- The chatbot's role (`pm_chatbot`) has no grant on any table. It can only
  read the `api` views, which run as the owner and so hit the same filter.
- No setting, or an empty one, means no rows. A malformed project ID is
  refused before it reaches SQL.
- Vendors are shared across projects, so a vendor is visible only if one of
  its contracts is.
- Child rows (SOV lines, CO line items, status events, chunks, provenance)
  repeat `project_id` and point at their parent with a composite foreign key,
  so a row can't claim a different project from its parent. A chunk can only
  exist for a document matched to the same project, and an unmatched document
  can't be published.
- The executive (PX-201) sees all five projects through the same mechanism,
  because their Simplifier list holds all five.

Figures for any past date come from `api.contract_summary_as_of(date)`,
which reads each change order's status history: SC-2401-01 is $1,245,000.00
on April 1, 2025 and $1,400,325.00 from April 18, 2025.

## Run the tests

Needs Python 3.11+ and PostgreSQL 16 with pgvector.

```bash
pip install -e ".[dev]"

# With Docker
docker compose up -d db
PM_ADVISOR_TEST_ADMIN_DSN=postgresql://postgres:postgres@127.0.0.1:5433/postgres pytest

# Or with a local install: the tests start a temporary server themselves
PG_BIN=/usr/lib/postgresql/16/bin pytest
```

Each run creates its own database and login roles and drops them afterwards.

To load the sample into a database you keep and print the access scorecard:

```bash
pm-advisor-migrate --dsn postgresql://admin@host/pm_advisor
pm-advisor-seed    --dsn postgresql://<pipeline login>@host/pm_advisor
pm-advisor-evals   --dsn postgresql://<chatbot login>@host/pm_advisor
```

## Known limits to handle in later steps

- **The chatbot login can set its own scope.** `app.allowed_projects` is a
  session setting, so any SQL the chatbot login runs could change it. That is
  safe while the chatbot only calls fixed, parameterized tools (step 6). If a
  text-to-SQL tool is added later, its statements must go through a guard
  that allows a single read-only query and nothing that changes settings.
- **Filtered vector search at scale.** The filter is applied inside the
  query, so results are not thinned on the sample. With an HNSW index over
  many chunks, pgvector 0.8's iterative index scans
  (`SET hnsw.iterative_scan = relaxed_order`) are needed to keep that true,
  so check which pgvector version the Azure server offers. Step 5 should test
  this with a large chunk set.
- **Embedding size** is `vector(1536)`, for Azure OpenAI
  text-embedding-3-small. A different model needs a migration.
