# PM advisor

A chatbot that answers project managers' questions about their project,
contract and change order PDFs, with every figure cited and every answer
limited to the projects Simplifier says the PM can see.

The design is in the Claude Doc *PM Advisor: document ingestion design*. This
repository follows its build plan: **step 1, Foundation** and **step 2, read
and sort** are here.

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
| Eval harness (access suite; matching and table scores from step 2) | `src/pm_advisor/evals/` |
| Tests | `tests/` |
| Sample data: 39 fictional PDFs and their ground truth | `testdata/sample-pdfs/` |

Everything in `testdata/` is made up for testing. Real documents never go in
this repository.

## Step 2: Read, sort and match

Done when all 39 sample PDFs land on the right project and contract. They do:
39 of 39 are matched automatically, with 0 in review and 0 on a wrong
project, and every schedule of values and change order line table reads back
with the manifest's line count and amounts (241 of 241).

Pipeline stages 2 to 4 from the design, reading a folder laid out like the
SharePoint library (SharePoint sync is step 8):

| Stage | What it does | Where |
|---|---|---|
| 2 Text and layout | Text layer per page, footer removed, tables per page and joined across pages. A page with no text goes to review; no OCR. | `src/pm_advisor/ingest/textlayer.py` |
| 3 Classify | Project summary, subcontract (layout A), work order (layout B) or change order, from the title on page 1 and the folder and file name. | `src/pm_advisor/ingest/classify.py` |
| 4 Match | Project from the path and from page 1; a change order's contract; duplicates. | `src/pm_advisor/ingest/matching.py` |
| Record | `pm.documents` and `pm.ingest_runs`; `pm.review_queue` lists what waits. | `src/pm_advisor/ingest/store.py`, `db/migrations/0006_*` |
| Score | Matching, classification and line tables against `manifest.json`. | `src/pm_advisor/evals/matching.py` |

A file goes live (status `matched`) only when the path and page 1 name the
same known project, and for contracts and change orders, the same document
number when the file name has one. Anything else goes to review with its
reasons and up to three candidate projects, and its `project_id` stays empty
so row-level security hides it from every reader:

- path and text name different projects (a file in the wrong folder);
- the file name has another contract or change order number than page 1;
- no project number in the path, or none on page 1 (fuzzy candidates only);
- a project that is not on the known list;
- the title contradicts the folder, or there is no recognised title;
- a second file with the same contract or change order number;
- a change order pointing at another project's contract;
- a page with no text, or a file that can't be read (quarantined).

A change order whose contract is not matched yet waits in `pending_link`
with its project set, and links on a later run. Reruns are safe: the same
file and path add nothing, a file moved to another folder is matched again,
and published or reviewer-confirmed documents are never touched.

```bash
# Dry run with the scorecard, no database
pm-advisor-ingest testdata/sample-pdfs \
  --projects testdata/sample-pdfs/manifest-csv/projects.csv \
  --manifest testdata/sample-pdfs/manifest.json

# Record in the database
pm-advisor-ingest DIR --dsn postgresql://<pipeline login>@host/pm_advisor --projects projects.csv
```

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

- **Document numbers follow the sample.** `PRJ-2401`, `SC-2401-01` and
  `CO-2401-003` are the patterns in `src/pm_advisor/ingest/ids.py`. The real
  library's numbering, and whether its folders carry project numbers, are
  still open questions; change the patterns there once they are known.
- **The known project list is a CSV.** It stands in for Simplifier's project
  list endpoint, which is still to be confirmed.
- **No LLM tie-breaker yet.** Classification ties go to review. The fuzzy
  match is a simple word overlap that only ranks candidates for a reviewer.
- **Page text is kept in `ingest_runs.output`.** Fine for the sample; at
  scale it belongs in Blob Storage next to the PDF.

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
