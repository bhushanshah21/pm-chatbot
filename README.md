# PM advisor

A chatbot that answers project managers' questions about their project,
contract and change order PDFs, with every figure cited and every answer
limited to the projects Simplifier says the PM can see.

The design is in the Claude Doc *PM Advisor: document ingestion design*. This
repository follows its build plan: **step 1, Foundation**, **step 2, read
and sort**, **step 3, extraction and publishing**, **step 4, the review
screen**, **step 5, search** and **step 6, the chatbot API** are here.

## Try it on your machine: one-command demo

`pm-advisor-demo` sets up everything on a local Postgres and opens the chat
page: it makes a database of its own (`pm_advisor_demo`), creates its
logins, runs the migrations, reads, checks and publishes the 39 sample PDFs
from the recorded extraction answers (no Claude call), builds the search
index, and starts the chat page with the stand-in Simplifier and a sign-in
page listing the sample people. Pick one and ask away; every figure links to
its PDF page.

- **Free mode** (the default) makes no paid call at all. A stand-in model
  answers the 63 sample questions from `testdata/chat/questions.json`, each
  person's shown as buttons under the question box, with every figure read
  from the database and checked against its cited page. Anything else gets a
  note that free mode can't answer it. Search uses the free test embedder.
- **Live mode** (`--mode live`) has Claude answer any question, on
  `ANTHROPIC_API_KEY`, roughly 5 to 10 cents a question (from the live eval's
  estimate). Search uses OpenAI embeddings if `OPENAI_API_KEY` is set (Azure
  OpenAI if its variables are), otherwise the free test embedder.

Every run resets the demo database, so it always starts clean; `--reuse`
keeps the last one and starts in seconds. The demo only ever drops a
database it made itself. Logins get new random passwords on each run.

In PowerShell, from the repository folder, with Docker Desktop running:

```powershell
pip install -e ".[dev]"

# The database: Postgres 16 with pgvector. Skip this if yours is already running.
$env:PM_ADVISOR_DB_PORT = "5443"      # the host port; docker-compose.yml defaults to 5433
docker compose up -d db

# Free mode: opens http://127.0.0.1:8080/ in your browser
pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres

# Live mode: Claude answers
$env:ANTHROPIC_API_KEY = "sk-ant-..."
$env:OPENAI_API_KEY = "sk-..."        # optional: real embeddings for search
pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres --mode live

# Next time, start faster on the same data
pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres --reuse

# See each question's trace in this window, as JSON lines
pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres --trace log

# Or in Langfuse (see "Traces in Langfuse" below)
pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres --trace langfuse

# Remove the demo database and its logins
pm-advisor-demo down --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres
```

**Tracing.** With `--trace log`, each question prints its spans in the
demo's terminal as JSON lines, all with the question's trace ID: the page
request, the access check and Simplifier calls, every tool call (which
projects it touched, how many sources it added), every Claude call with its
tokens and cost, and the number and citation check (see "Tracing: one
question end to end" below). In free mode the Claude calls are the stand-in
model's, so they carry no tokens or cost. A line can take up to 5 seconds to
appear, and the question and answer text are never in it. `pip install -e
".[dev]"` already includes what `log` needs. `--trace azure` sends the traces
to Application Insights instead (`APPLICATIONINSIGHTS_CONNECTION_STRING`, and
`pip install -e ".[azure]"`). The default, `auto`, does that only when the
connection string is set, and otherwise traces nothing. `$env:PM_ADVISOR_TRACE`
sets the same thing.

**Traces in Langfuse.** `--trace langfuse` sends the same traces to
[Langfuse](https://langfuse.com) over OpenTelemetry, signed in with a Langfuse
project's API keys. To run Langfuse on your own machine with Docker Desktop
(it needs ports 3000 and a few others that Langfuse's compose file lists):

```powershell
# Once, in a folder outside this repository: Langfuse's own Docker Compose setup.
# Its guide first writes a .env file of random secrets ("Create the secrets",
# run in Git Bash or WSL): https://langfuse.com/self-hosting/deployment/docker-compose
git clone https://github.com/langfuse/langfuse.git
cd langfuse
docker compose up -d
# Langfuse is up at http://localhost:3000 after 2 to 3 minutes
```

Open http://localhost:3000, sign up (the account lives in your local
Langfuse), make an organization and a project, then create a key pair under
the project's Settings, API Keys. Then, back in this repository:

```powershell
$env:LANGFUSE_PUBLIC_KEY = "pk-lf-..."
$env:LANGFUSE_SECRET_KEY = "sk-lf-..."
pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5443/postgres --trace langfuse
```

At start the demo checks that Langfuse answers and takes the keys, and
prints the link to the project's traces, or a warning saying what's wrong.
For Langfuse Cloud instead, also set `$env:LANGFUSE_BASE_URL` to
`https://cloud.langfuse.com` (or `https://us.cloud.langfuse.com`); the
traces then leave your machine. `pm-advisor-web serve` and `pm-advisor-chat`
take `--trace langfuse` with the same variables. `pip install -e ".[dev]"`
includes the exporter it needs (or `.[langfuse]` on its own).

What Langfuse shows: each question as one trace, listed as `POST /`, with
the PM's login as its user, and as a timeline under it the access check and
Simplifier calls, every tool call (with the projects it touched), every
Claude call as a generation with its model, tokens and cost, and the number
and citation check, each with its timing. Page loads and PDF opens are traces
of their own (`GET /`, `GET /doc/{document_id}`).

What it doesn't show, because no trace carries it: the question, the answer,
the tool arguments or any document text, so Langfuse's Input and Output
columns stay empty and its evaluations that read them have nothing to work
on. Conversations aren't grouped as sessions either, since the server keeps
no conversation. In free mode the Claude calls are the stand-in model's
(model `replay`, no tokens or cost); in live mode the cost is the list price
the chatbot works out for each call.

`--db-port 5443` is a shorter way to say the same admin connection (user and
password `postgres`, as in `docker-compose.yml`), and
`$env:PM_ADVISOR_DEMO_ADMIN_DSN` saves typing it each time. The admin login
needs to be allowed to create databases and roles. Other settings: `--port`
for the chat page (default 8080), `--database` for another demo database
name, `--no-browser`, `--claude-model` and `--trace`. Press Ctrl+C to stop.

The review screen with its three planted errors is still its own demo,
`pm-advisor-review demo` (step 4): in this one every sample PDF passes its
checks, so its review queue would be empty.

## Step 1: Foundation

Done when the database itself blocks every PM from projects outside their
access list. It does: the access suite runs 304 checks across 4 users and 5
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

## Step 3: Extract, check and publish

Done when field and table accuracy meet the gates and a contract's value
comes out right for any past date. With a correct reading of the 39 sample
PDFs, the pipeline publishes all 39, every amount, ID, date and table cell
matches the manifest, and every contract's value is right on every date a
change order moved it (SC-2401-01: $1,245,000.00 on April 1, 2025 and
$1,400,325.00 from April 18, 2025). How well Claude itself reads the PDFs is
measured by the live eval below.

| Stage | What it does | Where |
|---|---|---|
| 6 Field extraction | Claude fills a strict JSON schema per document type (subcontract, work order, change order, project summary) from the page text. Every value comes back exactly as printed, with its page and a quote. | `src/pm_advisor/extract/schemas.py`, `prompts.py`, `client.py` |
| Normalise | Printed values to typed ones: both date formats to ISO, `($47,250.00)` to -47250.00, `+6 days` to 6, vendors to one vendor ID. | `src/pm_advisor/ingest/normalize.py`, `extract/build.py`, `extract/ledger.py` |
| 7 Validate and score | Rule checks, listed below. The score is the share that pass; a document is published only when all pass. | `src/pm_advisor/extract/checks.py` |
| 8 Publish | One transaction per document: business rows, change order status history, one provenance row per value (page and quote), document status `published`. | `src/pm_advisor/extract/publish.py`, `db/migrations/0007_*` |
| Score | Field and table accuracy, vendors, point-in-time values and wrong published values, against `manifest.json`. | `src/pm_advisor/evals/extraction.py` |

Extraction calls the Claude API with the default model and effort set in
`src/pm_advisor/extract/client.py`, with structured outputs so the answer
always fits the schema, and the API's server-side fallback in case a request
is declined for policy reasons (the model that answered is recorded). Set
`PM_ADVISOR_EXTRACT_MODEL` or `--model` to use another.

**Checks before anything goes live.** A document goes to the review queue,
with the failed checks as reasons, when any of these fails:

- a required field is missing or a value can't be read;
- an amount, date, number, ID or status isn't word for word inside its quote
  on the cited page, or a text field's words aren't on its page;
- lines don't sum to the total, quantity x unit price isn't the amount, the
  schedule total isn't the contract value, or budget lines don't sum to the
  budget;
- a second, model-free reading of the same table (stage 5) disagrees with
  the model's lines;
- on a change order: prior sum + this change isn't the new sum, original +
  previously approved isn't the prior sum, revised completion isn't original
  + days, the original sum or completion isn't its contract's, or the
  "previously approved" figures aren't the change orders already approved on
  that contract; its status isn't read from the approval block, or a decided
  change order has no decision date;
- the IDs on the page aren't the project, contract and change order step 2
  matched, or the vendor doesn't resolve to one vendor;
- the contract or change order is already published from another file (a
  new version, or a status change that would move a contract value, is
  confirmed by a person first).

If the model gives no usable answer (a refusal, a cut-off or malformed
answer), the document goes to review too; it is not retried. Every 50th file
by hash is flagged for the design's 2% audit (`audit_sample` in the validate
run).

**Document text is untrusted.** A PDF can carry text written to steer the
model. The prompt marks the document as data and asks for any such text to
be reported in `notes`; page text can't close or open the prompt's own tags;
the model has no tools; and a figure it was talked into still has to be on
the page and fit the document's own arithmetic. A test plants an instruction
to report a different contract sum and shows the arithmetic catches it, and
the live job checks that Claude ignores it.

**Reruns are safe and free.** The raw answer is kept per run with the prompt
version (a hash of the prompt and schemas) and the model. A rerun reuses it
instead of calling the model, a published document is never extracted again,
and every write is keyed by business IDs and document ID.

```bash
# Offline, no database, no API key: recorded stand-in answers, scored
pm-advisor-extract testdata/sample-pdfs \
  --projects testdata/sample-pdfs/manifest-csv/projects.csv \
  --fixtures testdata/extraction-fixtures \
  --manifest testdata/sample-pdfs/manifest.json

# Live: Claude reads the PDFs (ant auth login, or set ANTHROPIC_API_KEY)
pm-advisor-extract testdata/sample-pdfs --projects ... --live --cache .extraction-cache \
  --manifest testdata/sample-pdfs/manifest.json

# Publish to the database (runs step 2 first for new files)
pm-advisor-extract DIR --projects projects.csv --live --dsn postgresql://<pipeline login>@host/pm_advisor
```

**Answer shape.** Claude returns the fields as one array of `{field, value,
page, quote}` entries (`field` is an enum of the document type's field
names; each field's description is listed in the user message), and the
client turns it back into one `{value, page, quote}` per field. The first
live run showed that one schema object per field made a grammar the API
would not compile (`The compiled grammar is too large`). A request the API
rejects now sends that document to review with the API's reason, instead of
stopping the run.

**Recorded answers.** `testdata/extraction-fixtures/` holds one answer per
sample PDF in the exact shape of the schema, so the pipeline, the checks and
publishing run in CI with no key and no cost. They are stand-ins built from
the manifest by `testdata/tools/make_extraction_fixtures.py` (each value
found on its page next to its label), not recorded Claude output: they show
that a correct reading becomes correct rows, not that the model reads
correctly.

**Live eval in CI.** The `extraction-live` job runs when the repository has
an `ANTHROPIC_API_KEY` secret (Settings, Secrets and variables, Actions). On
pull requests and pushes it sends only the 5 files in
`testdata/live-sample.txt` to Claude (a project summary, the 34-line schedule
across pages, a work order with a printed vendor ID, a change order with prior
approved changes and a credit in parentheses), answers the other 34 from the
recorded fixtures so the cross-document checks still have their contracts,
and scores just those 5 with the same gates: $0.28 the first time it called
the model (Dec 24 2026, 17,175 input and 10,431 output tokens). All 39, plus the planted-instruction check, run only when started
by hand (Actions, ci, Run workflow, `live_docs` = `all`): roughly $2 to $4
with the default model, scaled from that run. The job prints the actual
tokens and cost. The scorecard and misses show as notices on the
job, and the scorecard and Claude's answers are uploaded as an artifact
(`live-extraction`), which can be committed as recorded responses. Answers
are cached by exact request, so the job only calls the API when the prompt,
schemas, model or PDFs change.

```bash
# The same 5-file run locally
pm-advisor-extract testdata/sample-pdfs --projects testdata/sample-pdfs/manifest-csv/projects.csv \
  --live --sample testdata/live-sample.txt --fixtures testdata/extraction-fixtures \
  --cache .extraction-cache --manifest testdata/sample-pdfs/manifest.json
```

## Step 4: Review screen

Done when a deliberately broken value lands in the queue and the correction
is saved as ground truth. It does: a subcontract sum planted as
$1,254,000.00 (printed $1,245,000.00) waits in the queue with its two failed
checks; the reviewer types the printed value, every check runs again, two
PM Controls Managers approve, and the contract is published at
$1,245,000.00 with the fix in the audit trail and the whole answer saved as
ground truth (`tests/test_review_db.py`, and offline `tests/test_review.py`).

![The review screen after the fix](docs/step4-review-screen.png)

| Part | Where |
|---|---|
| Queue rules: corrections, re-checks, approvals, reject, new project or contract | `src/pm_advisor/review/service.py` |
| Corrections applied over the model's answer, second-review rule | `src/pm_advisor/review/corrections.py` |
| The screen (WSGI, server-rendered HTML, no JavaScript) | `src/pm_advisor/review/web.py`, `review.css` |
| Postgres store, ground truth export | `src/pm_advisor/review/store.py` |
| Who may use it: the PM Controls Manager role (CSV stand-in for Simplifier) | `src/pm_advisor/review/roles.py`, `testdata/review/reviewers.csv` |
| Audit trail, corrections, ground truth, the `pm_review` role, status `rejected` | `db/migrations/0008_review.sql` |
| In-memory store and a demo with planted errors | `src/pm_advisor/review/memory.py`, `demo.py` |

**What the reviewer sees.** The queue lists every document waiting, why
(the failed checks from step 3, or step 2's matching reasons), and since
when, with anything over the 2 business day turnaround marked. A document
shows its failed checks, every extracted field and table cell beside the
PDF page with the selected value boxed, and the page text with the quoted
line marked. Fields a failed check points at are highlighted.

**What the reviewer can do,** each one a row in `pm.review_actions` with
who, when, the old and the new value:

- correct a field (value, page, quote) or a table cell, and save: every
  step 3 check runs again on the corrected answer against what is
  published now. If a figure changes but its quote doesn't, the quote moves
  to the line where the new value is printed;
- approve and publish, only when every check passes. A corrected figure must
  still be printed on its page, so a value the document doesn't show can't
  be published. A corrected amount of $100,000 or more (`--second-review-over`)
  needs a second, different PM Controls Manager; a new correction resets the
  approvals;
- give the file its project, contract and change order. With figures
  already read, the checks re-run against the new match; without, it goes
  back to the pipeline (status `matched`, `match_method` `reviewer`);
- reject with a reason (status `rejected`, never picked up again).

Publishing writes exactly what step 3 writes for a clean document (business
rows, status history, provenance with the reviewer's run), plus a
`pm.ground_truth` row holding the published answer in the model's own shape,
with the corrected paths and the reviewers. `pm-advisor-review
export-ground-truth` writes those as recorded answers, the format of
`testdata/extraction-fixtures/`, so reviewed documents join the eval set.

**Safeguards.** The audit table is append-only: no role has UPDATE or
DELETE on it and a trigger refuses them, and TRUNCATE, even for the owner.
None of the review tables is readable by the chatbot. A document a reviewer
has started on is held for them: the pipeline doesn't re-run it. A form
opened before someone else changed the document is refused, and every form
carries a token tied to the user. Document text is shown escaped, and the
pages allow no scripts.

**Who gets in.** The screen asks a role source on every request whether the
signed-in user has the PM Controls Manager role. Until the Simplifier access
service exists (step 7) that is a CSV (`--roles`); `SimplifierRoleSource` is
the placeholder. The user comes from the platform's sign-in header
(`--auth-header X-MS-CLIENT-PRINCIPAL-NAME` behind Container Apps
authentication with Entra ID), or `--dev-user` on localhost. The screen's
database login is a member of `pm_review`.

```bash
# No database: the sample PDFs with three planted errors, in memory
pm-advisor-review demo --dev-user controls.manager@example.com
# then open http://127.0.0.1:8080/

# Against a database
pm-advisor-review serve --dsn postgresql://<review login>@host/pm_advisor \
  --roles reviewers.csv --pdf-root <library folder> --auth-header X-MS-CLIENT-PRINCIPAL-NAME
```

## Step 5: Search

Done when retrieval recall@5 reaches 90% on the question set. With the free
test embedder it is 58 of 60 (96.7%) on the 39 sample documents, with zero
results from outside the asking PM's projects; the real model's score comes
from the `retrieval-live` job below.

| Part | Where |
|---|---|
| Chunking: sections, 300 to 800 tokens, tables whole, page range, context line | `src/pm_advisor/search/chunking.py` |
| Embeddings: Azure OpenAI or OpenAI text-embedding-3-small, retries; a free fake for tests | `src/pm_advisor/search/embed.py` |
| Stage 9 for published documents, as the pipeline role | `src/pm_advisor/search/index.py` |
| Hybrid search, filters inside the search, `api.project_freshness` | `db/migrations/0009_search.sql` |
| The chatbot's search call and freshness | `src/pm_advisor/search/query.py` |
| 60 written questions and the recall@5 scorer | `testdata/search/questions.json`, `src/pm_advisor/evals/retrieval.py` |
| Command line: estimate, index, ask, eval | `src/pm_advisor/search/__main__.py` |

**Chunks.** A document is split at its own sections: articles and exhibits
in a subcontract, numbered terms in a work order, the description, cost
breakdown and approval block of a change order, the numbered sections of a
project summary. Short sections next to each other are packed up to about
300 tokens, nothing goes over 800, and tables (schedules of values, pricing
schedules, cost breakdowns, budget tables) are chunks of their own, whole,
even across pages (SC-2403-02's 34 lines are one chunk). Every line of the
page text lands in exactly one chunk. Each chunk keeps its page range and
section title, and a context line from the published rows, such as
`CO-2401-003 change order on SC-2401-04 | PRJ-2401 Harborview Medical Office
Building | Evergreen Mechanical Services`, because a clause rarely names its
vendor or project. The sample gives 153 chunks (59 tables), about 30,000
tokens.

**Search.** `api.search_chunks` runs a vector search and a keyword search
(Postgres full text, any of the question's words, so exact terms like
"liquidated damages" or a change order number count) and merges them by
reciprocal rank fusion. It runs as the chatbot, so row-level security
decides which chunks exist, and its own project, contract and document type
filters can only narrow that. Every filter is applied inside both searches,
not after, so a PM's results are never thinned by other projects' chunks:

- when the caller can see up to 20,000 chunks (`p_exact_limit`), every one
  is compared exactly. That covers each PM at 1,000 to 5,000 documents;
- above that the HNSW index is used, with pgvector 0.8's iterative scans
  (`hnsw.iterative_scan = relaxed_order`) so it keeps scanning until enough
  rows pass the filters, and the rows are put back in exact order. If the
  index still comes back short (older pgvector has no iterative scans), the
  exact search runs instead.

`tests/test_search_scale.py` checks this on 20,000 synthetic chunks over 50
projects, where one PM's project holds 2%: a plain index scan returns fewer
than 10 of its 10 nearest chunks, and the search returns all 10 through the
index, at least 8 of them the same as the exact search's. Microsoft's
extension list for Azure Database for PostgreSQL lists pgvector 0.8.7 for
recent PostgreSQL versions; check your server with
`SELECT extversion FROM pg_extension WHERE extname = 'vector'`.

**What else the chatbot gets.** Each result has its document, contract,
change order, section and pages, for the citation. `api.project_freshness`
gives each allowed project's last publish time and how many of its
documents wait in review, so an answer can say so. A document that leaves
published (sent back to review, or superseded) drops out of search at once.

**Reruns.** The index stage records a `chunk_embed` run per document with
the chunker version and embedding model; a rerun with both unchanged does
nothing, and a new model or chunker re-indexes, replacing each document's
chunks in one transaction. A failing embedding service is recorded per
document and retried on the next run.

```bash
# No database, no service: chunks and estimated cost for a folder
pm-advisor-search estimate testdata/sample-pdfs --projects testdata/sample-pdfs/manifest-csv/projects.csv

# Build the index (pipeline login); Azure OpenAI from AZURE_OPENAI_ENDPOINT,
# AZURE_OPENAI_EMBEDDING_DEPLOYMENT and AZURE_OPENAI_API_KEY
pm-advisor-search index --dsn postgresql://<pipeline login>@host/pm_advisor --embedder azure

# Ask as a sample user, and score the question set (chatbot login)
pm-advisor-search ask --dsn postgresql://<chatbot login>@host/pm_advisor --embedder azure --user PM-104 \
  "How many days notice does Granite Line need for a claim on Harborview?"
pm-advisor-search eval --dsn postgresql://<chatbot login>@host/pm_advisor --embedder azure
```

**The test embedder is not the real score.** CI uses a free, deterministic
embedder that hashes words, so tests cost nothing; it matches shared words,
not meaning. The `retrieval-live` job scores the same questions with
text-embedding-3-small when the repository has the Azure OpenAI secrets
(`AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`,
`AZURE_OPENAI_API_KEY`) or `OPENAI_API_KEY`. A run embeds about 31,000
tokens, well under one cent at $0.02 per million tokens.

## Step 8: SharePoint sync and ops

Done when a file added, renamed or deleted in a test library shows up
correctly within minutes. On a simulated library holding the sample PDFs it
does, end to end into what the chatbot can read:

| Change in the library | What the chatbot sees | When |
|---|---|---|
| File added | its figures, once extracted and checked | 10 minutes after its last change (the settle time), plus one sync interval |
| File renamed, or its folder renamed | the same document and figures, under the new path | next sync, about 30 seconds |
| File moved to another project's folder | nothing from it, until a reviewer confirms the project | next sync |
| File deleted | nothing from it: rows, totals and chunks gone at once | next sync |
| New content in the same file | the old version, until the new one publishes | settle time |
| File restored from the recycle bin | back as it was | settle time |

The real library waits on the Microsoft 365 admin (an app registration, or
the pipeline's managed identity, with `Sites.Selected` read on the one site).
So do the other half of the done line, labeling 50 to 100 real documents
through the review screen.

| Part | Where |
|---|---|
| Graph client: delta query, downloads, subscriptions, retries and Retry-After | `src/pm_advisor/sync/graph.py` |
| Sync engine: what each change means, the land stage, the nightly sweep | `src/pm_advisor/sync/engine.py` |
| Stages after landing (2 to 4, and 6 to 9 when given an extractor and embedder) | `src/pm_advisor/sync/process.py` |
| Notification endpoint and subscription upkeep | `src/pm_advisor/sync/webhook.py` |
| Raw copies by SHA-256 (folder, or Blob Storage by managed identity) | `src/pm_advisor/sync/blobs.py` |
| Simulated library and a fake Graph server for tests | `src/pm_advisor/sync/simulated.py` |
| Dashboard, alert rules, batch runner, JSON logs | `src/pm_advisor/ops/` |
| Schema: `ops` tables and views, `deleted` status, api views follow document status | `db/migrations/0010_sharepoint_sync.sql` |
| Azure alerts and budget | `infra/modules/alerts.bicep` |

**Files are keyed on their SharePoint item ID, not the path.** Graph's delta
query returns no paths and, when a folder is renamed, only the folder, so
the sync keeps every file and folder in `ops.source_items` and rebuilds
paths from the tree. A file lands once it has been unchanged for 10 minutes
(by SharePoint's own modified time), so a half-uploaded file is never read;
a file that can't be read is quarantined and tried again on its next
change. Same bytes as a live file elsewhere is a duplicate and doesn't land.

**Change notifications, with a nightly sweep as the safety net.** A Graph
notification only marks the library pending (the webhook answers at once);
the next sync tick runs the delta query. The nightly sweep lists the whole
library and compares it with what is known, so a missed notification, a
lapsed subscription or an expired delta link never loses a file or keeps a
deleted one. With no webhook yet, `--poll-minutes` runs the delta query on
a timer instead.

**What the chatbot sees now follows the document's status.** Until this step
only `api.documents` and `api.chunks` checked that a document was published.
Now every api business view does, so a deleted or moved file takes its
contract, SOV lines, change orders and totals with it. The raw copy and its
history stay for audit. A new version supersedes the old one only when it
publishes, so figures never go missing in between.

**Ops.** `pm-advisor-ops status` (or `serve`, a web page) shows documents by
status, what waits for each stage and since when, the review backlog in
business days, failures with their errors, sync health and backfill batches.
`pm-advisor-ops check` runs the design's alert rules and logs each firing
alert as a JSON line, which the Log Analytics rule in
`infra/modules/alerts.bicep` turns into an e-mail; dead letters alert from
Service Bus metrics directly, and a second rule fires if the check stops
running. `pm-advisor-sync backfill` lands the first load in batches of 100
and stops after a batch if more than 30% of it needs review, so thresholds
can be tuned before the queue floods; running it again carries on.

```bash
# The 39 sample PDFs in a simulated library, on an empty test database:
# backfill in batches, then a file added, renamed, moved and deleted
pm-advisor-sync simulate --dsn postgresql://<pipeline login>@localhost/<empty test db>

# Against SharePoint, once access is granted (see infra/README.md)
pm-advisor-sync backfill --site-id <site> --library "<library>" --blob-dir /data/raw --name initial
pm-advisor-sync run      --site-id <site> --library "<library>" --blob-dir /data/raw
pm-advisor-sync sweep    --site-id <site> --library "<library>" --blob-dir /data/raw     # nightly
pm-advisor-ops check     --dead-letters land=0,field-extract=0                         # every 15 minutes

# The review screen, showing the landed copies
pm-advisor-review serve --dsn ... --blob-dir /data/raw --auth-header X-MS-CLIENT-PRINCIPAL-NAME
```

Limits of this step:

- **The workers run in one process.** `IngestProcessor` runs the stages
  after landing in the sync itself. Splitting them onto the Service Bus
  queues is for the deployment, along with the container images and the
  Container Apps jobs (sync every 30 seconds, sweep nightly, subscription
  renewal daily, ops check every 15 minutes).
- **A published file moved to another project goes to review with its old
  project kept,** because its rows still point there; the reviewer reassigns
  or rejects it. Its figures are hidden meanwhile.
- **Business days ignore holidays.**
- **Not tested against real SharePoint.** The Graph client is tested against
  a fake Graph server built from Microsoft's documented behavior; the real
  library may differ in details (page sizes, hash fields, notification
  timing).
## Step 6: The chatbot

Done when answer accuracy is 95%, every figure is cited, and the access
suite shows zero leaks. On the 63 written questions with the replay model
(below) it is 63 of 63 right, 63 of 63 with every figure cited, and zero
leaks, and the tool-level access suite makes 712 calls with zero leaks. The
score with Claude itself comes from the `chat-live` job, started by hand.

| Part | Where |
|---|---|
| The answer loop: access list, Claude with the tools, the check, footnotes, freshness | `src/pm_advisor/chat/agent.py` |
| Eight fixed tools, all read-only, each in its own project scope | `src/pm_advisor/chat/tools.py` |
| Citations: one id per document page, what each page can back | `src/pm_advisor/chat/sources.py` |
| The number and citation check | `src/pm_advisor/chat/verify.py`, `figures.py` |
| Who sees what: the sample access list until Simplifier (step 7), the 8-hour cap | `src/pm_advisor/chat/access.py` |
| The JSON API (`POST /ask`) | `src/pm_advisor/chat/web.py` |
| 63 questions with answers from `manifest.json`, the grader, both access suites | `testdata/chat/questions.json`, `testdata/tools/make_chat_questions.py`, `src/pm_advisor/evals/answers.py` |
| Command line: ask, eval, serve | `src/pm_advisor/chat/__main__.py` |

**How a question is answered.** The asking user's project list comes
first; with no list, or one more than 8 hours old, the chatbot doesn't
answer. Claude then gets the question and eight tools, the design's fixed
tools before any free SQL:

| Tool | What it returns |
|---|---|
| `find` | names, places and numbers to project, contract and change order IDs ("BrightWire", "the medical office") |
| `get_project` | owner, location, PM, superintendent, budget, start and substantial completion, its contracts |
| `list_contracts` | original value, approved and pending change totals, current value and completion, by project or vendor or all (to compare) |
| `get_contract` | one contract's terms (retainage, liquidated damages per day, notice days, warranty, dates) and figures, with `as_of` for any past date |
| `list_change_orders` | by project, contract, vendor and status, with totals per status |
| `get_change_order` | reason, description, amount, days, status and date, who decided, why rejected, line items |
| `get_sov_lines` | the schedule of values |
| `search_contract_text` | contract wording from the step 5 hybrid search, with document and pages |

Each call runs as the chatbot login in a project scope built from the
user's list, so the database decides what exists. A project, contract,
change order or vendor outside the list gets exactly the answer an ID that
doesn't exist gets, and the answer never repeats what was asked for.
Figures come from the database (the `api` views), never from the model's
reading of a page: a current value is the database's own sum of the
original value and the approved change orders, and `as_of` uses each change
order's status history (SC-2401-01: $1,245,000.00 on April 1, 2025, cited
to the subcontract; $1,400,325.00 from April 18, 2025, cited to
CO-2401-001's new subcontract sum and the subcontract).

**Every figure cited.** Each figure in a tool result carries the ids of the
pages it is printed on, from `api.field_provenance` (written when the
document was published); a computed figure carries the pages it is computed
from; a search passage is cited by its pages. Claude must write each
figure followed by its id, like `$1,400,325.00 [S2]`. Before a PM sees the
answer, every amount, percentage, date and day count in it is matched
against the pages cited in the same sentence. A figure with no citation, or
one the cited page doesn't back, sends the answer back to Claude once with
the problems; if it fails again, the PM gets no figures, only a note that
the answer couldn't be checked. Figures the PM typed (the date in "on April
1, 2025") are exempt. The ids become numbered footnotes with the file name
and page, and a line per cited project says when its last document was
published and how many of its documents wait in review.

```
SC-2401-01 is now $1,400,325.00 [1, 2].

Sources:
[1] SC-2401-01_TerraFirm-Excavation.pdf, page 1
[2] CO-2401-001_Approved.pdf, page 1

PRJ-2401: as of the last document published on December 25, 2026.
```

**Claude's request.** Default model `claude-opus-5-5` (the same as
extraction; `PM_ADVISOR_CHAT_MODEL` or `--claude-model` to change), effort
`medium` (`PM_ADVISOR_CHAT_EFFORT`), adaptive thinking, strict tool
schemas, the API's server-side fallback for a declined request, and a cache
breakpoint on the newest message so each tool round reads the conversation
so far from cache. At most 8 tool rounds a question. The system prompt
tells Claude to use only tool results, to treat document text as data, not
to compute new figures, and to say it couldn't find something rather than
guess. The tools are read-only and parameterized, so a planted instruction
in a document can't change what is read or whose data it is. Logs carry the
user ID, the tools used, the outcome, tokens and cost, not the question text;
each question is also one trace (see "Tracing" below).

**The eval.** `testdata/chat/questions.json` holds 63 questions, written by
`testdata/tools/make_chat_questions.py` with every expected figure taken
from `manifest.json`: current and original values, values on past dates,
pending change orders per user, one change order, rejections, contract terms,
contract wording, project summaries, schedule of values lines, a vendor
across projects, comparisons, why a contract went up, and 10 questions
about projects outside the asker's list. An answer is right when it passed
the check, states every expected figure (to the cent), cites one of the
expected documents, has the expected words, and leaks nothing.

Access leaks are checked twice. At tool level (no model), every user calls
every tool on every project, contract, change order and vendor in the
sample, 712 calls, and any result or citation from a project outside their
list is a leak; a test widens the scope on purpose and the suite catches
it. At answer level, any cited page or tool result from outside the list,
or any amount in the answer that exists only on projects outside the list,
is a leak.

**The replay model is not Claude.** `ReplayModel` follows a written plan
of tool calls per question and fills an answer template from the results,
with no API, so CI can run the whole loop for free. Its 63 of 63 shows the
tools return the right figures with the right pages, the check holds, and
the grading works. How well Claude picks tools and writes answers is the
live score.

```bash
# Ask as a sample user (chatbot login; ant auth login, or set ANTHROPIC_API_KEY)
pm-advisor-chat ask --dsn postgresql://<chatbot login>@host/pm_advisor --embedder azure --user PM-104 \
  "What's the current value of the BrightWire contract on Harborview?"

# Score the questions; --model replay needs no API
pm-advisor-chat eval --dsn postgresql://<chatbot login>@host/pm_advisor --embedder azure --report chat-report.json

# The JSON API on localhost
pm-advisor-chat serve --dsn ... --embedder azure --dev-user PM-104
curl -s localhost:8090/ask -H 'Content-Type: application/json' -d '{"question": "Which change orders are pending?"}'
```

**Live eval in CI.** The `chat-live` job runs only when started by hand
(Actions, ci, Run workflow, `chat_live` checked) and the `ANTHROPIC_API_KEY`
secret is set, never on a push or pull request. It publishes the sample
from the recorded extraction answers (no Claude calls for that), searches
with the free fake embedder, sends the 63 questions to Claude and asserts
the gates. A full run is about 200 API calls, roughly $3 to $6 with the
default model (estimated from the replay run's conversation sizes: about
450,000 input tokens before caching and an assumed 700 output tokens per
call). The job prints the real tokens and cost, shows the scorecard and
every miss as notices, and uploads every answer as the `chat-live`
artifact. Locally: `PM_ADVISOR_CHAT_LIVE=1 pytest -s tests/test_chat_live.py`,
with `PM_ADVISOR_CHAT_ONLY=a01,a12` for a few questions.

## Step 7: Sign-in, Simplifier access and the chat page

Components 11 and 13. A PM signs in with Microsoft Entra ID, the access
service asks Simplifier which projects they have, and the chat page answers
only about those, with every source linked to its PDF page.

```
Entra sign-in (Container Apps Easy Auth) ──► login, e.g. priya.raman@company.com
  ──► pmId (Simplifier; mapping method still to confirm)
  ──► GET assigned-projects-by-PM/{pmId}   reused 15 minutes, saved to pm.access_snapshots
  ──► chatbot (step 6) inside that project list
  ──► citation link ──► GET user-have-access-to-project/{projectId} ──► 5-minute link to the PDF
```

- `src/pm_advisor/access/`: the Simplifier client (service user token in the
  `SimplifierToken` header, API key in `SimplifierApiKey`, 3 second timeout),
  the login to pmId mapping (`endpoint`, `table`, `same`, or the sample's
  emails), and `AccessService`. Every good fetch is saved through the
  `pm_access` login. When Simplifier is down, slow or answers with something
  unusable, the newest saved list is used and the page and the answer say how
  old it is; past 8 hours the chatbot stops answering until Simplifier is
  back. A login with no pmId gets no projects and a clear message, and is
  listed for the daily unmapped report.
- `src/pm_advisor/web/`: the chat page. Server-rendered HTML with one small
  script, a strict Content-Security-Policy, a form token per user, and the
  conversation carried in a field signed for that user. A citation is looked
  up inside the PM's projects as the chatbot login, confirmed with
  Simplifier's `user-have-access-to-project`, then opened through a link that
  works for 5 minutes and only for that user. `POST /access/refresh` (bearer
  token) lets Simplifier clear cached lists when its mapping changes.
- `pm_advisor.access.fake`: a stand-in Simplifier on localhost, built from
  the sample access list, with a switch to turn it off. The tests and local
  runs use it until the real instance's details arrive.

```bash
# Locally, with the stand-in Simplifier and a sign-in page that lists the sample people
pm-advisor-web serve --sign-in dev --fake-simplifier \
    --chatbot-dsn postgresql://<chatbot login>@localhost/pm_advisor \
    --access-dsn postgresql://<access login>@localhost/pm_advisor
# then open http://127.0.0.1:8080/

# What a login would get from the real Simplifier, once its details arrive
PM_ADVISOR_SIMPLIFIER_URL=... PM_ADVISOR_SIMPLIFIER_TOKEN=... PM_ADVISOR_SIMPLIFIER_API_KEY=... \
    pm-advisor-access check --pm-id endpoint --login someone@company.com
```

Hooking up the real systems is configuration: see
[docs/access-and-sign-in.md](docs/access-and-sign-in.md) for the Entra app
registration, the Easy Auth settings and the Simplifier settings, and the
questions still open with both teams.

Tests: `tests/test_access_service.py` and `tests/test_web.py` (no database)
and `tests/test_web_db.py` (the real chatbot with the replay model, saved
lists in Postgres, the real sample PDFs).

## Tracing: one question end to end

Each question asked on the chat page (or `POST /ask` on the JSON API) is one
OpenTelemetry trace, so one ID shows everything that happened for it:

```
POST /                       who asked, the outcome, how many sources, HTTP status
  access.allowed             the project list: cached or fetched, from Simplifier or the saved list, its age
    simplifier GET <path>    each Simplifier call, by endpoint template, with its HTTP status
  chat.ask                   status, rounds, tool calls, repairs, figures checked, tokens, cost, time
    claude.create            each Messages API call: model asked for and answered, tokens (cache reads and
                             writes too), cost at list price, stop reason, how many tool calls it asked for
    tool get_contract        each database tool: argument names, citations it added, projects it touched,
                             result size, errors
    chat.check_answer        the number and citation check: passed or not, figures, problems
```

Opening a cited PDF is its own trace (`GET /doc/{document_id}`, with
`access.can_open` and the `user-have-access-to-project` call). `/health` and
`/static` are not traced. A request that carries a W3C `traceparent` header
joins the caller's trace. Every log line written inside a trace carries its
ID: `trace=<id>` on the web page's log lines, `"trace_id"` on JsonLog lines,
and the JSON API returns it as `trace_id`.

The question text, the answer, tool argument values and document text are
never put on a span, as in the logs; logins are, as in the logs. A failed
span records only the exception's type; the stack trace stays in the error
log line with the same trace ID.

Where traces go, set by `--trace` or `PM_ADVISOR_TRACE`:

| Mode | Sends to | Needs |
|---|---|---|
| `auto` (default) | Application Insights if `APPLICATIONINSIGHTS_CONNECTION_STRING` is set, otherwise nowhere | |
| `azure` | Application Insights, signed in as the managed identity (`AZURE_CLIENT_ID`), or `az login` on a laptop | `pip install -e ".[azure]"` |
| `langfuse` | Langfuse's OpenTelemetry endpoint, `<LANGFUSE_BASE_URL>/api/public/otel/v1/traces` (default `http://localhost:3000`) | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`; `pip install -e ".[langfuse]"` |
| `log` | one JSON line per finished span on stdout, in JsonLog's shape | `pip install -e ".[tracing]"` |
| `off` | nowhere; the spans are OpenTelemetry's no-op API | |

Application Insights has local auth turned off, so `infra/main.bicep` gives
the chatbot identity Monitoring Metrics Publisher on it. The connection
string is the `appInsightsConnectionString` output. In Application Insights,
Transaction search finds a question by its trace ID (operation ID), and
`dependencies | where name == "claude.create"` sums tokens and cost per
model with `customDimensions["pm.cost_usd"]`. The Azure exporter also sends
Microsoft its own usage counts; set `APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL=true`
to stop that.

```bash
# On a laptop: the chat page with each span printed as a JSON line
pip install -e ".[tracing]"
pm-advisor-web serve --trace log --chatbot-dsn ... --fake-simplifier --sign-in dev --model replay
```

The tests check the trace with an in-memory exporter, no Azure connection
(`tests/test_tracing.py` without a database, and the real tools in `tests/test_web_db.py`).

## How access works

```
PM question ──► access service gets allowed projects from Simplifier (step 7)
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

On Windows, the `.gitattributes` file keeps Git from changing line endings in
the sample PDFs and the migrations. A clone made on Windows before that file
was added has rewritten them, so the sample PDFs no longer match their recorded
hashes and every document goes to review. Check it out again once, after
committing or stashing your work, because `reset --hard` drops uncommitted
changes (or make a fresh clone):

```bash
git pull
git rm -r --cached -q .
git reset --hard
```

To load the sample into a database you keep and print the access scorecard:

```bash
pm-advisor-migrate --dsn postgresql://admin@host/pm_advisor
pm-advisor-seed    --dsn postgresql://<pipeline login>@host/pm_advisor
pm-advisor-evals   --dsn postgresql://<chatbot login>@host/pm_advisor
```

## Known limits to handle in later steps

- **The review screen covers corrections, not new versions.** A second
  file for a contract or change order that is already published (the "not
  already published from another file" check) can only be rejected for now;
  marking it the current version and superseding the old one is still to
  build. Rows can't be added to or removed from a table on the screen
  either, only corrected.
- **The review screen is a single-process server** (`wsgiref`), enough for
  one role's queue. Put it behind the Container Apps ingress with built-in
  authentication; the PDFs it shows come from a folder until Blob Storage
  holds them (step 8).

- **Document numbers follow the sample.** `PRJ-2401`, `SC-2401-01` and
  `CO-2401-003` are the patterns in `src/pm_advisor/ingest/ids.py`. The real
  library's numbering, and whether its folders carry project numbers, are
  still open questions; change the patterns there once they are known.
- **The known project list is a CSV.** It stands in for Simplifier's project
  list endpoint, which is still to be confirmed.
- **Which models may read contract text is your security team's call.**
  The design sends contract text only to models in your own Azure
  subscription; step 3 uses the Claude API directly, as chosen for the
  build. Settle this before real documents go through it. The API key
  belongs in Key Vault for the deployed workers (step 8), never in code.
- **The stand-in answers are cleaner than a model.** The offline scorecard
  is 100% by construction; the live eval is the real accuracy number.
- **Long change order descriptions and addresses that wrap** are checked
  word by word, not as one exact span, because the text layer can interleave
  two columns. Figures are always checked exactly.
- **No LLM tie-breaker yet.** Classification ties go to review. The fuzzy
  match is a simple word overlap that only ranks candidates for a reviewer.
- **Page text is kept in `ingest_runs.output`.** Fine for the sample; at
  scale it belongs in Blob Storage next to the PDF.

- **The chatbot login can set its own scope.** `app.allowed_projects` is a
  session setting, so any SQL the chatbot login runs could change it. That is
  safe while the chatbot only calls fixed, parameterized tools (step 6). If a
  text-to-SQL tool is added later, its statements must go through a guard
  that allows a single read-only query and nothing that changes settings.
- **Keyword search is Postgres full text, not BM25,** and there is no
  reranking model after the merge. Add one if the real question set needs it.
- **The deployed index stage needs its key in Key Vault** (step 8), or a
  managed identity once an Azure SDK is added; today it reads environment
  variables.
- **The chatbot's users are the sample's user IDs.** The API takes the
  signed-in identity as the user ID (PM-104) and their projects from
  `pm_access.csv`. Mapping an Entra sign-in to a Simplifier pmId, saving
  each fetched list in `access_snapshots` and the cache-clearing call are
  the Simplifier access service (step 7); `AccessSource` is the seam.
- **The leak check reads project numbers from document numbers.** It finds
  a result's projects from `PRJ-`, `SC-` and `CO-` numbers, which carry the
  project number in the sample. When the real numbering is known
  (`ingest/ids.py`), the check should read `project_id` fields instead.
- **No free SQL tool yet.** The design adds a read-only text-to-SQL tool
  over the views only if the eval shows the fixed tools fall short; that
  needs the guard noted above for `app.allowed_projects`.
- **Budget lines and milestones** are in the database but not offered as
  tools yet; they have no page provenance.
- **No conversation memory on the server.** The API takes earlier turns as
  `history` from the caller (the web app, step 7); citation ids start over
  each question.
- **Embedding size** is `vector(1536)`, for Azure OpenAI
  text-embedding-3-small. A different model needs a migration.
