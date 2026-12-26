"""The one-command local demo (pm-advisor-demo) against a real Postgres server:
the setup a person runs, then the chat page in free mode over HTTP, with no
call to Claude or any paid service.

Each test uses a demo database of its own name, so it never touches a
pm_advisor_demo database someone keeps on the same server.
"""

import html
import http.cookiejar
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from wsgiref.simple_server import WSGIRequestHandler, make_server

import psycopg
import pytest
from psycopg import sql

from pm_advisor.demo import __main__ as cli
from pm_advisor.demo.local import (FREE_NOTICE, FREE_ONLY, LIVE_NOTICE, READY, DemoError, build_app, database_state,
                                   login_name, setup, teardown)

from .langfuse_helpers import PUBLIC, SECRET, FakeLangfuse

PRIYA = "priya.raman@summitpeak.example"
DANA = "dana.whitfield@summitpeak.example"


@pytest.fixture
def name(server_dsn):
    name = f"pm_demo_t{secrets.token_hex(4)}"
    yield name
    teardown(server_dsn, name, say=lambda _: None)


@pytest.fixture
def no_claude(monkeypatch):
    """Free mode must not even build a Claude client."""
    import anthropic

    def refuse(*a, **k):
        raise AssertionError("free mode tried to call Claude")
    monkeypatch.setattr(anthropic, "Anthropic", refuse)


class _Quiet(WSGIRequestHandler):
    def log_message(self, fmt, *a):
        pass


class Browser:
    """The chat page over real HTTP, with cookies, like a person's browser."""

    def __init__(self, app):
        self.httpd = make_server("127.0.0.1", 0, app, handler_class=_Quiet)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.page = ""

    def get(self, path):
        with self.opener.open(self.base + path, timeout=30) as r:
            body = r.read()
            self.page = body.decode() if r.headers.get_content_type() == "text/html" else ""
            return r.status, r.headers.get_content_type(), body

    def post(self, path, form):
        with self.opener.open(self.base + path, urllib.parse.urlencode(form).encode(), timeout=60) as r:
            self.page = r.read().decode()
            return r.status

    def sign_in(self, login):
        self.post("/dev/sign-in", {"login": login})

    def hidden(self, field):
        return html.unescape(re.search(rf"name='{field}' value='([^']*)'", self.page).group(1))

    def offered(self):
        return [html.unescape(q) for q in re.findall(r"<button name='question' value='([^']*)'", self.page)]

    def ask(self, question):
        return self.post("/", {"csrf": self.hidden("csrf"), "history": self.hidden("history"), "question": question})

    def answers(self):
        return re.findall(r"<div class='a [^']*'>(.*?)</div>", self.page, re.S)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_setup_then_a_free_mode_question_over_http(server_dsn, name, no_claude):
    db = setup(server_dsn, name=name, say=lambda _: None)
    assert (db.published, db.documents, db.in_review, db.reused) == (39, 39, [], False)
    assert db.new_chunks > 100
    with psycopg.connect(server_dsn, autocommit=True) as admin:
        assert database_state(admin, name) == READY

    demo = build_app(db, mode="free")
    browser = Browser(demo.app)
    try:
        status, _, _ = browser.get("/dev/sign-in")
        assert status == 200 and "Priya Raman" in browser.page and "Helena Brooks" in browser.page
        assert html.escape(FREE_NOTICE, quote=True) in browser.page

        browser.sign_in(PRIYA)
        assert "You can ask about 2 projects" in browser.page
        offered = browser.offered()
        assert len(offered) == 31 and "What's the current value of the TerraFirm contract on Harborview?" in offered

        # One click on a sample question: the answer comes from the database, cited to the PDF page.
        assert browser.ask(offered[0]) == 200
        assert "$1,400,325.00" in browser.answers()[0]
        link = html.unescape(re.findall(r"href='(/doc/[0-9a-f-]{36}\?page=\d+)'", browser.page)[0])
        status, kind, pdf = browser.get(link)
        assert status == 200 and kind == "application/pdf" and pdf.startswith(b"%PDF")

        # A question free mode has no plan for gets a plain note, not a guess.
        browser.get("/")
        browser.ask("Who designed the Harborview lobby?")
        assert html.escape(FREE_ONLY, quote=True) in browser.answers()[-1]

        # Another person sees only their own project and their own sample questions.
        browser.get("/dev/sign-out")
        browser.sign_in(DANA)
        assert "You can ask about 1 project" in browser.page and len(browser.offered()) == 12
        browser.ask("What's the current value of the TerraFirm contract on Harborview?")
        assert "$1,400,325.00" not in browser.page
    finally:
        browser.close()
        demo.stop()


def test_rerunning_resets_or_reuses_the_demo_database(server_dsn, name, no_claude):
    first = setup(server_dsn, name=name, say=lambda _: None)
    again = setup(server_dsn, name=name, say=lambda _: None)            # reset: everything again, new passwords
    assert not again.reused and again.published == 39 and again.dsns["pm_chatbot"] != first.dsns["pm_chatbot"]
    with pytest.raises(psycopg.OperationalError):                        # the old passwords no longer work
        psycopg.connect(first.dsns["pm_chatbot"]).close()

    kept = setup(server_dsn, name=name, reuse=True, say=lambda _: None)  # --reuse: nothing loaded twice
    assert kept.reused and kept.new_chunks == 0 and kept.documents == 0
    demo = build_app(kept, mode="free")
    browser = Browser(demo.app)
    try:
        browser.sign_in(PRIYA)
        browser.ask("What's the current value of the TerraFirm contract on Harborview?")
        assert "$1,400,325.00" in browser.answers()[0]
    finally:
        browser.close()
        demo.stop()


def test_live_mode_says_claude_answers(server_dsn, name):
    class Stub:
        model = "stub"

    db = setup(server_dsn, name=name, reuse=True, say=lambda _: None)
    demo = build_app(db, mode="live", model=Stub())
    browser = Browser(demo.app)
    try:
        browser.sign_in(PRIYA)
        assert html.escape(LIVE_NOTICE, quote=True) in browser.page and "Sample questions to try" in browser.page
    finally:
        browser.close()
        demo.stop()


def test_a_database_the_demo_did_not_make_is_never_dropped(server_dsn, name):
    with psycopg.connect(server_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with pytest.raises(DemoError, match="didn't make"):
            setup(server_dsn, name=name, say=lambda _: None)
        with pytest.raises(DemoError, match="didn't make"):
            teardown(server_dsn, name, say=lambda _: None)
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            assert database_state(admin, name) == ""
    finally:
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


def test_down_removes_the_database_and_logins(server_dsn, name, capsys):
    setup(server_dsn, name=name, say=lambda _: None)
    assert cli.main(["down", "--admin-dsn", server_dsn, "--database", name]) == 0
    with psycopg.connect(server_dsn, autocommit=True) as admin:
        assert database_state(admin, name) is None
        logins = [login_name(name, r) for r in ("pm_pipeline", "pm_chatbot", "pm_access")]
        assert admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (logins,)).fetchone()[0] == 0
    assert cli.main(["down", "--admin-dsn", server_dsn, "--database", name]) == 0
    assert "no demo database" in capsys.readouterr().out


QUESTION = "What's the current value of the TerraFirm contract on Harborview?"
TRACE_ENV = ("PM_ADVISOR_TRACE", "APPLICATIONINSIGHTS_CONNECTION_STRING", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
             "LANGFUSE_BASE_URL", "LANGFUSE_HOST")


def run_demo_and_ask(server_dsn, name, out, extra_args, extra_env=None) -> str:
    """Start the command itself, ask Priya's TerraFirm question over HTTP, stop
    it as Ctrl+C would (so the last spans are written), and return its output."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k not in TRACE_ENV} | (extra_env or {})
    with out.open("w") as fh:
        proc = subprocess.Popen([sys.executable, "-m", "pm_advisor.demo", "--admin-dsn", server_dsn,
                                 "--database", name, "--port", str(port), "--no-browser", *extra_args],
                                stdout=fh, stderr=subprocess.STDOUT, env=env)
    try:
        browser = Browser.__new__(Browser)
        browser.base = f"http://127.0.0.1:{port}"
        browser.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        for _ in range(240):
            assert proc.poll() is None, out.read_text()
            try:
                browser.get("/health")
                break
            except OSError:
                time.sleep(0.5)
        browser.sign_in(PRIYA)
        browser.ask(QUESTION)
        assert "$1,400,325.00" in browser.answers()[0]
    finally:
        proc.send_signal(signal.SIGTERM)                    # ends it like Ctrl+C
        proc.wait(timeout=30)
    text = out.read_text()
    assert "Stopped." in text, text
    return text


def assert_one_question_trace(spans: list[dict], attrs) -> None:
    root = next(s for s in spans if s["name"] == "POST /" and attrs(s).get("pm.status") == "answered")
    trace = [s for s in spans if s["trace_id"] == root["trace_id"]]
    names = {s["name"] for s in trace}
    assert {"POST /", "access.allowed", "chat.ask", "claude.create", "tool find", "tool get_contract",
            "chat.check_answer"} <= names
    ask = next(s for s in trace if s["name"] == "chat.ask")
    assert attrs(ask)["pm.status"] == "answered" and attrs(ask)["pm.tools"] == ["find", "get_contract"]
    assert QUESTION not in json.dumps(spans) and "1,400,325" not in json.dumps(spans)


@pytest.mark.skipif(os.name == "nt", reason="stops the demo with a POSIX SIGTERM")
def test_trace_log_prints_each_question_as_one_trace(server_dsn, name, tmp_path):
    """The command itself with --trace log: one question is one trace of JSON
    lines on the terminal, from the page request down to each tool call."""
    text = run_demo_and_ask(server_dsn, name, tmp_path / "demo.out", ["--trace", "log"])
    assert "Tracing: each question prints its spans here" in text
    spans = [json.loads(line) for line in text.splitlines() if line.startswith('{"ts"')]
    assert_one_question_trace(spans, lambda s: s)
    assert QUESTION not in text


@pytest.mark.skipif(os.name == "nt", reason="stops the demo with a POSIX SIGTERM")
def test_trace_langfuse_sends_each_question_to_langfuse(server_dsn, name, tmp_path):
    """--trace langfuse: the same trace goes to Langfuse's OpenTelemetry endpoint
    with the project's keys; each Claude call carries what makes it a generation
    there, the asker is the trace's user, and no question or answer text is sent."""
    fake = FakeLangfuse().start()
    try:
        text = run_demo_and_ask(server_dsn, name, tmp_path / "demo.out", ["--trace", "langfuse"],
                                {"LANGFUSE_PUBLIC_KEY": PUBLIC, "LANGFUSE_SECRET_KEY": SECRET,
                                 "LANGFUSE_BASE_URL": fake.url})
    finally:
        fake.stop()
    assert f"Tracing: each question goes to Langfuse as one trace (the POST / ones): {fake.url}/project/" in text
    assert "Warning" not in text
    assert fake.batches and all(h.get("x-langfuse-ingestion-version") == "4" for h in fake.headers)
    spans = fake.spans()
    assert_one_question_trace(spans, lambda s: s["attributes"])
    root = next(s for s in spans if s["name"] == "POST /" and s["attributes"].get("pm.status") == "answered")
    assert root["attributes"]["user.id"] == PRIYA and root["resource"]["service.name"] == "pm-advisor-demo"
    claude = [s["attributes"] for s in spans if s["name"] == "claude.create" and s["trace_id"] == root["trace_id"]]
    assert claude and all(a["gen_ai.operation.name"] == "chat" and a["gen_ai.request.model"] == "replay"
                          and a["gen_ai.usage.input_tokens"] == 0 for a in claude)


def test_wrong_langfuse_keys_are_flagged_at_start(server_dsn):
    fake = FakeLangfuse().start()
    try:
        page, problem = cli.check_langfuse({"LANGFUSE_PUBLIC_KEY": PUBLIC, "LANGFUSE_SECRET_KEY": "sk-lf-wrong",
                                            "LANGFUSE_BASE_URL": fake.url})
        assert page == fake.url and "doesn't accept" in problem
        page, problem = cli.check_langfuse({"LANGFUSE_PUBLIC_KEY": PUBLIC, "LANGFUSE_SECRET_KEY": SECRET,
                                            "LANGFUSE_BASE_URL": fake.url + "/"})
        assert page == f"{fake.url}/project/demo-project/traces" and problem is None
    finally:
        fake.stop()
