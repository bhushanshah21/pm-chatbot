"""Step 5 against the real embedding model. Skipped unless an embedding
service is configured (the Azure OpenAI variables, or OPENAI_API_KEY).

CI runs this in the retrieval-live job: the 39 sample documents are
published from the recorded extraction answers (no Claude calls), chunked,
embedded with text-embedding-3-small, and the 60 written questions are
scored. The whole run embeds about 31,000 tokens: well under one cent at
$0.02 per million tokens.
"""

import os

import psycopg
import pytest

from pm_advisor.evals.retrieval import load_questions, score_retrieval
from pm_advisor.extract.publish import extract_into_db
from pm_advisor.search.embed import embedder_from_env
from pm_advisor.search.index import index_published
from pm_advisor.seed.load_manifest import load_access_csv

from .conftest import fresh_database
from .extract_helpers import EditedExtractor
from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR

CONFIGURED = all(os.environ.get(k) for k in (
    "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "AZURE_OPENAI_API_KEY")) or bool(
    os.environ.get("OPENAI_API_KEY"))
pytestmark = pytest.mark.skipif(not CONFIGURED, reason="no embedding service configured")


def test_recall_at_5_with_the_real_model(server_dsn):
    embedder = embedder_from_env("auto")
    with fresh_database(server_dsn) as dsns:
        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            extract_into_db(conn, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
            report = index_published(conn, embedder)
        assert report.documents == 39 and not report.failed
        with psycopg.connect(dsns["pm_chatbot"], autocommit=True) as conn:
            score = score_retrieval(conn, embedder, load_questions(), load_access_csv(SAMPLE_DIR))
    lines = score.lines() + [f"embedded {report.usage.tokens:,} tokens for the index "
                             f"(${report.usage.cost_usd:.4f}), {report.usage.retries} retries"]
    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### Retrieval with the real embedding model\n\n```\n" + "\n".join(lines) + "\n```\n")
    assert score.passed, "\n".join(lines)
