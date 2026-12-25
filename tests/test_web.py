"""Step 7, component 13: the chat web page, with Entra sign-in as Azure's
Easy Auth passes it, the access service on the stand-in Simplifier, and a
stand-in chatbot (the real one, on the database, is test_web_db.py).
No database, no API calls.
"""

import datetime as dt
import io
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from pm_advisor.access.fake import API_KEY, TOKEN, FakeSimplifier
from pm_advisor.access.service import AccessService
from pm_advisor.access.simplifier import EndpointResolver, SimplifierClient, SimplifierConfig
from pm_advisor.access.store import MemorySnapshotStore
from pm_advisor.web.app import ChatWebApp, DocRef, FolderPdfStore
from pm_advisor.web.auth import DevSignIn, EasyAuth, principal_header

SAMPLE = Path(__file__).resolve().parents[1] / "testdata" / "sample-pdfs"
TENANT = "11111111-2222-3333-4444-555555555555"
PRIYA, MARCUS = "priya.raman@summitpeak.example", "marcus.ellery@summitpeak.example"
DOCS = {
    "0b6a8f9e-0000-4000-8000-000000002401": DocRef("0b6a8f9e-0000-4000-8000-000000002401", "PRJ-2401",
                                                   "PRJ-2401_Harborview-Medical-Office/02_contracts/"
                                                   "SC-2401-03_BrightWire-Electrical.pdf"),
    "0b6a8f9e-0000-4000-8000-000000002402": DocRef("0b6a8f9e-0000-4000-8000-000000002402", "PRJ-2402",
                                                   "PRJ-2402_Willow-Creek-Elementary/02_contracts/"
                                                   "SC-2402-01_Pinnacle-Roofing.pdf"),
}
HARBORVIEW_DOC, WILLOW_DOC = DOCS
NOTES = ["PRJ-2401: as of the last document published on April 18, 2025.",
         "Your project access as of 5:30 PM UTC on December 25."]
ANSWER = "The current value is $2,479,280.00 [1].\n\n- one <b>point</b> [1]\n- two [7]"


class Clock:
    def __init__(self):
        self.t = dt.datetime(2026, 12, 25, 17, 30, tzinfo=dt.timezone.utc)

    def __call__(self):
        return self.t


class FakeChat:
    """Stands in for ChatService.ask: cites the first allowed document."""

    def __init__(self, access):
        self.access, self.calls = access, []

    def __call__(self, login, question, history):
        self.calls.append((login, question, list(history)))
        acc = self.access.allowed(login)
        doc = next(d for d in DOCS.values() if d.project_id in acc.projects)
        return SimpleNamespace(
            text=ANSWER + f"\n\nSources:\n[1] {doc.file_name}, page 2\n\n" + "\n".join(NOTES),
            status="answered", notes=NOTES,
            sources=[{"id": "S1", "document_id": doc.document_id, "document": "SC-2401-03",
                      "file": doc.file_name, "project_id": doc.project_id, "page_start": 2, "page_end": 2,
                      "quotes": ["secret quote not shown"]}])


@pytest.fixture
def world():
    fake = FakeSimplifier().start()
    clock = Clock()
    client = SimplifierClient(SimplifierConfig(fake.url, token=TOKEN, api_key=API_KEY,
                                               pm_id_lookup_path="pm-id-by-login/{login}", timeout_s=0.5))
    access = AccessService(client, EndpointResolver(client), MemorySnapshotStore(), clock=clock)
    chat = FakeChat(access)

    def documents(projects, document_id):
        d = DOCS.get(document_id)
        return d if d and d.project_id in projects else None

    app = ChatWebApp(ask=chat, access=access, identify=EasyAuth(TENANT), documents=documents,
                     pdfs=FolderPdfStore(SAMPLE), secret=b"k" * 32, sign_in_url=EasyAuth.sign_in_url,
                     sign_out_url=EasyAuth.sign_out_url, refresh_token="refresh-secret", clock=clock,
                     project_names=lambda ps: {"PRJ-2401": "Harborview Medical Office Building"})
    yield SimpleNamespace(app=app, fake=fake, clock=clock, chat=chat, access=access)
    fake.stop()


def call(app, method, path, user=None, form=None, headers=None, raw=None):
    body = raw if raw is not None else (urlencode(form).encode() if form is not None else b"")
    query = ""
    if "?" in path:
        path, query = path.split("?", 1)
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
               "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/x-www-form-urlencoded",
               "wsgi.input": io.BytesIO(body)}
    if user:
        environ["HTTP_X_MS_CLIENT_PRINCIPAL"] = principal_header(user, user.split("@")[0].title(), TENANT)
        environ["HTTP_X_MS_CLIENT_PRINCIPAL_NAME"] = user
        environ["HTTP_X_MS_CLIENT_PRINCIPAL_IDP"] = "aad"
    for k, v in (headers or {}).items():
        environ["HTTP_" + k.upper().replace("-", "_")] = v
    got = {}

    def start_response(status, hdrs):
        got["status"], got["headers"] = status, dict(hdrs)
    out = b"".join(app(environ, start_response))
    return got["status"], got["headers"], out


def hidden(page: bytes, name: str) -> str:
    import html
    return html.unescape(re.search(rf"name='{name}' value='([^']*)'".encode(), page).group(1).decode())


def ask(world, user, question, page=None):
    page = page or call(world.app, "GET", "/", user)[2]
    return call(world.app, "POST", "/", user, {"csrf": hidden(page, "csrf"), "history": hidden(page, "history"),
                                               "question": question})


# -- sign-in -------------------------------------------------------------------------------------

def test_without_sign_in_every_page_goes_to_microsoft_sign_in(world):
    for path in ("/", f"/doc/{HARBORVIEW_DOC}?page=1"):
        status, headers, _ = call(world.app, "GET", path)
        assert status == "302 Found" and headers["Location"] == "/.auth/login/aad?post_login_redirect_uri=/"


def test_easy_auth_principal():
    auth = EasyAuth(TENANT)
    env = {"HTTP_X_MS_CLIENT_PRINCIPAL": principal_header("Priya.Raman@SummitPeak.example", "Priya Raman", TENANT,
                                                          "oid-1"), "HTTP_X_MS_CLIENT_PRINCIPAL_IDP": "aad"}
    me = auth(env)
    assert (me.login, me.name, me.oid, me.tenant) == (PRIYA, "Priya Raman", "oid-1", TENANT)
    other_tenant = {"HTTP_X_MS_CLIENT_PRINCIPAL": principal_header(PRIYA, "P", "99999999-0000-0000-0000-000000000000")}
    assert auth(other_tenant) is None
    assert auth({**env, "HTTP_X_MS_CLIENT_PRINCIPAL_IDP": "github"}) is None
    assert auth({"HTTP_X_MS_CLIENT_PRINCIPAL": "not base64 json!"}) is None
    assert EasyAuth()({"HTTP_X_MS_CLIENT_PRINCIPAL_NAME": " Marcus.Ellery@summitpeak.example "}).login == MARCUS


def test_dev_sign_in_cookie(world):
    dev = DevSignIn(b"d" * 32, {PRIYA: "Priya Raman"})
    app = ChatWebApp(ask=world.chat, access=world.access, identify=dev, documents=lambda p, d: None,
                     pdfs=FolderPdfStore(SAMPLE), secret=b"k" * 32, sign_in_url=dev.sign_in_url,
                     sign_out_url=dev.sign_out_url, dev=dev, clock=world.clock)
    status, _, page = call(app, "GET", "/dev/sign-in")
    assert status == "200 OK" and b"Priya Raman" in page
    status, headers, _ = call(app, "POST", "/dev/sign-in", form={"login": PRIYA})
    cookie = headers["Set-Cookie"].split(";")[0]
    status, _, page = call(app, "GET", "/", headers={"Cookie": cookie})
    assert status == "200 OK" and b"PRJ-2401" in page and b"PRJ-2402" not in page
    forged = cookie.replace("priya.raman", "helena.brooks")
    assert call(app, "GET", "/", headers={"Cookie": forged})[0] == "302 Found"


# -- the chat page ---------------------------------------------------------------------------

def test_the_page_shows_only_the_pms_simplifier_projects(world):
    status, headers, page = call(world.app, "GET", "/", PRIYA)
    assert status == "200 OK"
    assert b"You can ask about 2 projects" in page and b"PRJ-2401" in page and b"PRJ-2403" in page
    assert b"PRJ-2402" not in page and b"PRJ-2404" not in page and b"PRJ-2405" not in page
    assert b"Harborview Medical Office Building" in page and b"From Simplifier at 9:30 AM today" in page
    assert "script-src 'self'" in headers["Content-Security-Policy"] and headers["Cache-Control"] == "no-store"
    assert b"<script>" not in page and b"onclick" not in page


def test_asking_shows_the_answer_with_linked_sources(world):
    status, _, page = ask(world, PRIYA, "What's the BrightWire contract worth?")
    assert status == "200 OK"
    assert world.chat.calls == [(PRIYA, "What's the BrightWire contract worth?", [])]
    assert b"$2,479,280.00 <sup><a href='#src-1'>[1]</a></sup>" in page
    assert b"one &lt;b&gt;point&lt;/b&gt;" in page                   # answer text is escaped
    assert b"two [7]" in page                                         # no source 7: left as text
    assert f"/doc/{HARBORVIEW_DOC}?page=2".encode() in page and b"SC-2401-03_BrightWire-Electrical.pdf" in page
    assert b"secret quote" not in page
    assert b"as of the last document published" in page
    assert page.count(b"SC-2401-03_BrightWire-Electrical.pdf") == 1 and b"Sources:" not in page
    assert b"5:30 PM UTC" not in page                                # the banner gives the local time instead


def test_the_conversation_carries_over_and_cannot_be_forged(world):
    _, _, page = ask(world, PRIYA, "First question")
    _, _, page = ask(world, PRIYA, "Second question", page)
    assert world.chat.calls[-1][2] == [("First question", ANSWER)]
    assert page.count(b"class='turn'") == 2
    # Someone else's signed history, or an edited one, is dropped.
    priya_history = hidden(page, "history")
    marcus_page = call(world.app, "GET", "/", MARCUS)[2]
    call(world.app, "POST", "/", MARCUS, {"csrf": hidden(marcus_page, "csrf"), "history": priya_history,
                                          "question": "Third"})
    assert world.chat.calls[-1][0] == MARCUS and world.chat.calls[-1][2] == []


def test_a_form_without_the_users_token_is_refused(world):
    marcus_page = call(world.app, "GET", "/", MARCUS)[2]
    status, _, _ = call(world.app, "POST", "/", PRIYA, {"csrf": hidden(marcus_page, "csrf"), "question": "x"})
    assert status == "403 Forbidden"
    assert call(world.app, "POST", "/", PRIYA, {"question": "x"})[0] == "403 Forbidden"
    assert world.chat.calls == []


def test_an_unmapped_login_is_told_why_and_cannot_ask(world):
    status, _, page = call(world.app, "GET", "/", "new.hire@summitpeak.example")
    assert b"isn't linked to a user in Simplifier" in page and b" disabled" in page
    ask(world, "new.hire@summitpeak.example", "anything")
    assert world.chat.calls == []


# -- the 8-hour cap with Simplifier switched off ----------------------------------------------------

def test_simplifier_off_answers_from_the_saved_list_then_stops_after_8_hours(world):
    call(world.app, "GET", "/", PRIYA)                         # a good fetch at 9:30 AM Pacific
    world.fake.switch_off()
    world.clock.t += dt.timedelta(hours=3)
    status, _, page = ask(world, PRIYA, "Still there?")
    assert b"Simplifier isn't answering, so this is your project list as of 9:30 AM today" in page
    assert b"PRJ-2401" in page and world.chat.calls[-1][1] == "Still there?"

    world.clock.t += dt.timedelta(hours=5, minutes=1)          # 8 hours 1 minute after the fetch
    calls = len(world.chat.calls)
    status, _, page = ask(world, PRIYA, "And now?")
    assert b"more than 8 hours ago, so I can't answer until Simplifier is back" in page
    assert b" disabled" in page and len(world.chat.calls) == calls
    assert call(world.app, "GET", f"/doc/{HARBORVIEW_DOC}?page=1", PRIYA)[0] == "503 Service Unavailable"

    world.fake.switch_on()
    world.clock.t += dt.timedelta(minutes=2)
    status, _, page = ask(world, PRIYA, "Back?")
    assert b"From Simplifier at" in page and world.chat.calls[-1][1] == "Back?"


def test_simplifier_off_with_no_saved_list(world):
    world.fake.switch_off()
    _, _, page = call(world.app, "GET", "/", MARCUS)
    assert b"no saved list for you yet" in page and b" disabled" in page


# -- citation links ---------------------------------------------------------------------------------

def test_a_citation_opens_the_pdf_through_a_short_lived_link_for_this_user(world):
    status, headers, _ = call(world.app, "GET", f"/doc/{HARBORVIEW_DOC}?page=2", PRIYA)
    assert status == "303 See Other"
    link = headers["Location"]
    assert re.fullmatch(rf"/pdf/{HARBORVIEW_DOC}/\d{{10}}/[0-9a-f]{{64}}#page=2", link)
    path = link.split("#")[0]
    status, headers, body = call(world.app, "GET", path, PRIYA)
    assert status == "200 OK" and headers["Content-Type"] == "application/pdf" and body.startswith(b"%PDF")
    assert 'filename="SC-2401-03_BrightWire-Electrical.pdf"' in headers["Content-Disposition"]
    # The link is useless to anyone else, and after 5 minutes.
    assert call(world.app, "GET", path, MARCUS)[0] == "403 Forbidden"
    world.clock.t += dt.timedelta(minutes=5, seconds=1)
    assert call(world.app, "GET", path, PRIYA)[0] == "403 Forbidden"


def test_a_document_outside_the_pms_projects_does_not_open(world):
    assert call(world.app, "GET", f"/doc/{WILLOW_DOC}?page=1", PRIYA)[0] == "404 Not Found"
    assert call(world.app, "GET", f"/doc/{WILLOW_DOC}?page=1", MARCUS)[0] == "303 See Other"


def test_a_document_does_not_open_when_simplifier_says_no(world):
    real = world.fake.answer
    world.fake.answer = lambda p: (200, ["PX-201"]) if p.startswith("/user-have-access-to-project/") else real(p)
    status, _, page = call(world.app, "GET", f"/doc/{HARBORVIEW_DOC}?page=1", PRIYA)
    assert status == "403 Forbidden" and b"Simplifier doesn&#x27;t list you" in page


def test_pdf_store_stays_inside_its_folder(tmp_path):
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4")
    (tmp_path / "notes.txt").write_text("x")
    store = FolderPdfStore(tmp_path)
    assert store.read("a.pdf") == b"%PDF-1.4"
    assert store.read("../a.pdf") is None and store.read("notes.txt") is None and store.read("/etc/passwd") is None


# -- Simplifier's refresh call ----------------------------------------------------------------------

def test_the_refresh_call_needs_its_token_and_makes_a_removal_immediate(world):
    call(world.app, "GET", "/", PRIYA)
    world.fake.access["PM-104"] = ["PRJ-2401"]
    assert call(world.app, "POST", "/access/refresh", raw=b"{}", headers={"Authorization": "Bearer nope"})[0] == \
        "401 Unauthorized"
    assert b"PRJ-2403" in call(world.app, "GET", "/", PRIYA)[2]          # still cached
    status, _, _ = call(world.app, "POST", "/access/refresh", raw=b'{"login": "Priya.Raman@summitpeak.example"}',
                        headers={"Authorization": "Bearer refresh-secret"})
    assert status == "200 OK"
    page = call(world.app, "GET", "/", PRIYA)[2]
    assert b"PRJ-2403" not in page and b"You can ask about 1 project<" in page


def test_static_files_and_health(world):
    assert call(world.app, "GET", "/health")[0] == "200 OK"
    status, headers, body = call(world.app, "GET", "/static/chat.js")
    assert status == "200 OK" and headers["Content-Type"].startswith("text/javascript") and b"submit" in body
    assert call(world.app, "GET", "/static/../app.py")[0] == "404 Not Found"
