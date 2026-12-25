"""Step 7 end to end in the database: a PM signs in (Entra, as Easy Auth
passes it), the access service asks the stand-in Simplifier, the real
chatbot answers through the chatbot login with the replay model (no API
calls), saved lists live in pm.access_snapshots through the access login,
and a citation opens the real sample PDF.

This is the step's done line on mocks: each PM sees only their Simplifier
projects, and with Simplifier switched off the chatbot answers from the saved
list until it is 8 hours old, then stops.
"""

import datetime as dt
import re
from types import SimpleNamespace

import psycopg
import pytest

from pm_advisor.access.fake import API_KEY, TOKEN, FakeSimplifier
from pm_advisor.access.service import AccessService
from pm_advisor.access.simplifier import EndpointResolver, SimplifierClient, SimplifierConfig
from pm_advisor.access.store import PgSnapshotStore, Snapshot
from pm_advisor.chat.agent import ChatService, ReplayModel
from pm_advisor.db.session import project_scope
from pm_advisor.evals.answers import load_questions, plans
from pm_advisor.extract.publish import extract_into_db
from pm_advisor.search.embed import FakeEmbedder
from pm_advisor.search.index import index_published
from pm_advisor.web.app import ChatWebApp, DocRef, FolderPdfStore
from pm_advisor.web.auth import EasyAuth

from .conftest import fresh_database
from .extract_helpers import EditedExtractor
from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR
from .test_web import Clock, call, hidden
from .tracing_helpers import all_text, by_name, memory, one, parent_of, tid

PRIYA, MARCUS, HELENA = ("priya.raman@summitpeak.example", "marcus.ellery@summitpeak.example",
                         "helena.brooks@summitpeak.example")
QUESTIONS = {q["id"]: q for q in load_questions()}
A01 = QUESTIONS["a01"]          # PM-104: TerraFirm on Harborview, $1,400,325.00
A03 = QUESTIONS["a03"]          # PM-117: Pinnacle on Willow Creek, $1,207,000.00


@pytest.fixture(scope="module")
def published(server_dsn):
    with fresh_database(server_dsn) as dsns:
        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            results, _ = extract_into_db(conn, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
            assert {r.status for r in results} == {"published"}
            index_published(conn, FakeEmbedder())
        yield dsns


@pytest.fixture
def world(published):
    fake = FakeSimplifier().start()
    clock = Clock()
    client = SimplifierClient(SimplifierConfig(fake.url, token=TOKEN, api_key=API_KEY,
                                               pm_id_lookup_path="pm-id-by-login/{login}", timeout_s=0.5))
    store = PgSnapshotStore(lambda: psycopg.connect(published["pm_access"], autocommit=True))
    access = AccessService(client, EndpointResolver(client), store, clock=clock)
    model = ReplayModel(plans(list(QUESTIONS.values())))
    chatbot = psycopg.connect(published["pm_chatbot"], autocommit=True)

    def ask(login, question, history):
        return ChatService(chatbot, access, model, FakeEmbedder(), today=dt.date(2026, 12, 25),
                           clock=clock).ask(login, question, history)

    def documents(projects, document_id):
        with project_scope(chatbot, projects) as scoped:
            row = scoped.execute("SELECT document_id::text, project_id, source_uri FROM api.documents "
                                 "WHERE document_id = %s", (document_id,)).fetchone()
        return DocRef(*row) if row else None

    def project_names(projects):
        with project_scope(chatbot, projects) as scoped:
            return dict(scoped.execute("SELECT project_id, name FROM api.projects").fetchall())

    app = ChatWebApp(ask=ask, access=access, identify=EasyAuth(), documents=documents,
                     pdfs=FolderPdfStore(SAMPLE_DIR), secret=b"s" * 32, sign_in_url=EasyAuth.sign_in_url,
                     sign_out_url=EasyAuth.sign_out_url, project_names=project_names, clock=clock)
    yield SimpleNamespace(app=app, fake=fake, clock=clock, access=access, store=store, dsns=published)
    chatbot.close()
    fake.stop()
    with psycopg.connect(published["pm_access"], autocommit=True) as conn:
        conn.execute("DELETE FROM pm.access_snapshots")


def ask(world, user, question):
    page = call(world.app, "GET", "/", user)[2]
    return call(world.app, "POST", "/", user, {"csrf": hidden(page, "csrf"), "history": hidden(page, "history"),
                                               "question": question})


def doc_links(page: bytes) -> list[str]:
    return re.findall(rb"href='(/doc/[0-9a-f-]{36}\?page=\d+)'", page)


def test_each_pm_sees_only_their_projects_and_gets_cited_answers(world):
    status, _, page = call(world.app, "GET", "/", PRIYA)
    assert b"You can ask about 2 projects" in page and b"Harborview Medical Office Building" in page
    assert b"Willow Creek" not in page

    status, _, page = ask(world, PRIYA, A01["question"])
    assert status == "200 OK" and b"$1,400,325.00" in page
    links = doc_links(page)
    assert links, "every figure links to its page"
    # The citation opens the real PDF, through a link only Priya can use.
    status, headers, _ = call(world.app, "GET", links[0].decode(), PRIYA)
    assert status == "303 See Other"
    status, headers, pdf = call(world.app, "GET", headers["Location"].split("#")[0], PRIYA)
    assert status == "200 OK" and pdf.startswith(b"%PDF")
    # Marcus can't open Priya's source, and the same question finds nothing of Harborview for him.
    assert call(world.app, "GET", links[0].decode(), MARCUS)[0] == "404 Not Found"
    _, _, page = ask(world, MARCUS, A01["question"])
    assert b"$1,400,325.00" not in page

    _, _, page = ask(world, MARCUS, A03["question"])
    assert b"$1,207,000.00" in page
    _, _, page = ask(world, HELENA, A03["question"])                 # the executive sees every project
    assert b"$1,207,000.00" in page and b"You can ask about 5 projects" in page


def test_one_question_is_one_trace_through_the_real_tools(world):
    """The trace with the database tools: every tool call is a span under the
    question, touching only the asker's projects, and nothing of the question
    or the answer is on any span."""
    page = call(world.app, "GET", "/", PRIYA)[2]
    spans = memory()
    status, _, page = call(world.app, "POST", "/", PRIYA, {"csrf": hidden(page, "csrf"),
                                                          "history": hidden(page, "history"),
                                                          "question": A01["question"]})
    assert status == "200 OK" and b"$1,400,325.00" in page
    done = spans.get_finished_spans()
    root = one(done, "POST /")
    trace = [s for s in done if tid(s) == tid(root)]
    ask_span = one(trace, "chat.ask")
    tools = [s for s in trace if s.name.startswith("tool ")]
    claude = by_name(trace, "claude.create")
    assert tools and all(parent_of(trace, s) is ask_span for s in tools + claude)
    assert all(s.attributes["pm.tool.error"] is False for s in tools)
    assert sum(s.attributes["pm.tool.new_sources"] for s in tools) > 0
    touched = {p for s in tools for p in s.attributes.get("pm.tool.projects", ())}
    assert touched and touched <= {"PRJ-2401", "PRJ-2403"}
    assert len(claude) == ask_span.attributes["pm.claude_requests"] == ask_span.attributes["pm.rounds"] + 1
    assert ask_span.attributes["pm.tool_calls"] == len(tools) and ask_span.attributes["pm.status"] == "answered"
    assert one(trace, "chat.check_answer").attributes["pm.check.ok"] is True
    assert root.attributes["pm.sources"] >= 1
    text = all_text(trace)
    assert A01["question"] not in text and "1,400,325" not in text


def test_saved_lists_are_written_through_the_access_login(world):
    call(world.app, "GET", "/", PRIYA)
    snap = world.store.latest(PRIYA)
    assert snap.projects == ("PRJ-2401", "PRJ-2403") and snap.source == "simplifier"
    with psycopg.connect(world.dsns["pm_chatbot"], autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM pm.access_snapshots")


def test_the_8_hour_cap_with_simplifier_switched_off(world):
    call(world.app, "GET", "/", PRIYA)                                # fetched from Simplifier
    world.fake.switch_off()

    world.clock.t += dt.timedelta(hours=7, minutes=30)
    _, _, page = ask(world, PRIYA, A01["question"])
    assert b"$1,400,325.00" in page                                   # still answered...
    assert b"Simplifier isn't answering, so this is your project list as of 9:30 AM today" in page
    assert page.count(b"SC-2401-01_TerraFirm-Excavation.pdf") == 1    # sources listed once, as links

    world.clock.t += dt.timedelta(minutes=31)                          # 8 hours 1 minute
    _, _, page = ask(world, PRIYA, A01["question"])
    assert b"$1,400,325.00" not in page and b"more than 8 hours ago" in page

    # The chatbot itself refuses too, whoever calls it.
    with psycopg.connect(world.dsns["pm_chatbot"], autocommit=True) as conn:
        answer = ChatService(conn, world.access, ReplayModel(plans([A01])), FakeEmbedder(),
                             clock=world.clock).ask(PRIYA, A01["question"])
    assert answer.status == "no_access" and "8 hours" in answer.text and not answer.tool_calls

    world.fake.switch_on()
    world.clock.t += dt.timedelta(minutes=2)
    _, _, page = ask(world, PRIYA, A01["question"])
    assert b"$1,400,325.00" in page and b"From Simplifier at" in page


def test_saved_lists_survive_a_restart(world):
    """A new access service (a restarted container) with Simplifier down still has the saved list."""
    call(world.app, "GET", "/", PRIYA)
    world.fake.switch_off()
    client = SimplifierClient(SimplifierConfig(world.fake.url, token=TOKEN, api_key=API_KEY, timeout_s=0.3,
                                               pm_id_lookup_path="pm-id-by-login/{login}"))
    fresh = AccessService(client, EndpointResolver(client), world.store, clock=world.clock)
    acc = fresh.allowed(PRIYA)
    assert acc.source == "saved list" and acc.projects == ["PRJ-2401", "PRJ-2403"]


def test_snapshot_store_keeps_the_newest_and_prunes_old_rows(world):
    t0 = dt.datetime(2026, 12, 24, 1, 0, tzinfo=dt.timezone.utc)
    world.store.save(Snapshot("x@y.example", ("PRJ-2401",), t0))
    world.store.save(Snapshot("x@y.example", ("PRJ-2402",), t0 + dt.timedelta(hours=9)))
    assert world.store.latest("x@y.example").projects == ("PRJ-2402",)
    with psycopg.connect(world.dsns["pm_access"], autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM pm.access_snapshots WHERE user_id = 'x@y.example'").fetchone()[0] == 1
