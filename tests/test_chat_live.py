"""Step 6 with Claude: the 63 written questions through the real model, scored
against the design's gates (95% right, every figure cited, zero leaks).

Runs only when asked: ANTHROPIC_API_KEY (or another credential the SDK
finds) and PM_ADVISOR_CHAT_LIVE=1. In CI that is the chat-live job, started
by hand (Actions, ci, Run workflow, chat_live = true). Each full run calls
the API about 200 times, roughly $3 to $6 with the default model; the job
prints the real tokens and cost.

    PM_ADVISOR_CHAT_LIVE=1 PM_ADVISOR_TEST_ADMIN_DSN=... pytest -s tests/test_chat_live.py
    PM_ADVISOR_CHAT_ONLY=a01,a12,a54   only those questions
    PM_ADVISOR_CHAT_REPORT=chat-report.json   every answer, its tools, tokens and cost

The documents are published from the recorded extraction answers (no Claude
calls for that) and searched with the free fake embedder unless
PM_ADVISOR_CHAT_EMBEDDER names a real one.
"""

import datetime as dt
import json
import os
from pathlib import Path

import psycopg
import pytest

from pm_advisor.chat.access import StaticAccessSource
from pm_advisor.chat.agent import ChatService, ClaudeModel
from pm_advisor.evals.answers import load_questions, score_answers
from pm_advisor.extract.publish import extract_into_db
from pm_advisor.search.embed import embedder_from_env
from pm_advisor.search.index import index_published
from pm_advisor.seed.load_manifest import load_access_csv

from .conftest import fresh_database
from .extract_helpers import EditedExtractor
from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR

pytestmark = pytest.mark.skipif(os.environ.get("PM_ADVISOR_CHAT_LIVE") != "1",
                                reason="live chat eval runs only with PM_ADVISOR_CHAT_LIVE=1 (it calls Claude)")


def test_claude_answers_meet_the_gates(server_dsn, manifest):
    embedder = embedder_from_env(os.environ.get("PM_ADVISOR_CHAT_EMBEDDER", "fake"))
    questions = load_questions()
    only = os.environ.get("PM_ADVISOR_CHAT_ONLY")
    if only:
        questions = [q for q in questions if q["id"] in set(only.split(","))]
    with fresh_database(server_dsn) as dsns:
        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            results, _ = extract_into_db(conn, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
            assert {r.status for r in results} == {"published"}
            index_published(conn, embedder)
        with psycopg.connect(dsns["pm_chatbot"], autocommit=True) as conn:
            service = ChatService(conn, StaticAccessSource(load_access_csv(SAMPLE_DIR)), ClaudeModel(), embedder,
                                  today=dt.date(2026, 12, 25))

            def progress(g):
                print(f"{g.qid} {'ok  ' if g.right else 'MISS'} {g.user} {g.question}"
                      + ("" if g.right else f" -> {'; '.join(g.reasons)}"), flush=True)
            score = score_answers(service, questions, manifest, on_answer=progress)
    print(score.summary())
    report = os.environ.get("PM_ADVISOR_CHAT_REPORT")
    if report:
        Path(report).write_text(json.dumps(score.to_json(), indent=1, default=str))
    assert not score.leaks, score.leaks
    assert score.passed, score.summary()
