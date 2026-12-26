"""Tracing without a database or Azure: a question asked on the chat page is
one trace, from the page request through the access check, each Simplifier
call, each Claude call and each tool call to the answer check, with tokens,
cost and timing on the spans and never the question text. Spans go to an
in-memory exporter; the stand-in Simplifier is a real HTTP server on localhost.
The same trace with the real tools on the database is in test_web_db.py.
"""

import base64
import datetime as dt
import io
import json
import logging
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode

from pm_advisor.access.fake import API_KEY, TOKEN, FakeSimplifier
from pm_advisor.access.service import AccessService
from pm_advisor.access.simplifier import EndpointResolver, SimplifierClient, SimplifierConfig
from pm_advisor.access.store import MemorySnapshotStore
from pm_advisor.chat.agent import PRICES, ChatService, _block
from pm_advisor.chat.web import ChatApp
from pm_advisor.ops import tracing
from pm_advisor.ops.logs import JsonLog
from pm_advisor.search.embed import FakeEmbedder
from pm_advisor.web.app import ChatWebApp, FolderPdfStore, route_template
from pm_advisor.web.auth import EasyAuth

from .test_web import PRIYA, SAMPLE, TENANT, Clock, call, hidden
from .tracing_helpers import all_text, by_name, memory, one, parent_of, tid

QUESTION = "Zebra-7731: what is the BrightWire contract on Harborview worth today?"
MODEL = "claude-opus-5-5"


def reply(content, stop, input_tokens, output_tokens, cache_read=0, cache_write=0):
    return SimpleNamespace(content=content, stop_reason=stop, model=MODEL, id=f"msg_{input_tokens}",
                           usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                                                 cache_read_input_tokens=cache_read,
                                                 cache_creation_input_tokens=cache_write))


class Scripted:
    """Claude stand-in: asks for one tool (one the tools don't have, so no
    database is needed), then answers without figures."""
    model, effort = MODEL, "medium"

    def __init__(self):
        self.responses = [
            reply([_block(type="tool_use", id="toolu_1", name="lookup_everything",
                          input={"text": "Zebra-7731 BrightWire"})], "tool_use", 1200, 80, cache_write=900),
            reply([_block(type="text", text="I couldn't find that among your projects.")], "end_turn",
                  300, 40, cache_read=1100),
        ]

    def create(self, system, messages, tools):
        return self.responses.pop(0)


@pytest.fixture
def spans():
    return memory()


@pytest.fixture
def world(spans):
    fake = FakeSimplifier().start()
    clock = Clock()
    client = SimplifierClient(SimplifierConfig(fake.url, token=TOKEN, api_key=API_KEY,
                                               pm_id_lookup_path="pm-id-by-login/{login}", timeout_s=0.5))
    access = AccessService(client, EndpointResolver(client), MemorySnapshotStore(), clock=clock)
    holder = SimpleNamespace(ask=None)

    def ask(login, question, history):
        if holder.ask:
            return holder.ask(login, question, history)
        return ChatService(None, access, Scripted(), FakeEmbedder(), today=dt.date(2026, 12, 25),
                           clock=clock).ask(login, question, history)

    app = ChatWebApp(ask=ask, access=access, identify=EasyAuth(TENANT), documents=lambda p, d: None,
                     pdfs=FolderPdfStore(SAMPLE), secret=b"k" * 32, sign_in_url=EasyAuth.sign_in_url,
                     sign_out_url=EasyAuth.sign_out_url, clock=clock, project_names=lambda ps: {})
    yield SimpleNamespace(app=app, fake=fake, access=access, clock=clock, holder=holder)
    fake.stop()


def ask_page(world, question=QUESTION, headers=None):
    page = call(world.app, "GET", "/", PRIYA)[2]
    world.access.forget()        # so the question's own trace asks Simplifier
    return call(world.app, "POST", "/", PRIYA, {"csrf": hidden(page, "csrf"), "history": hidden(page, "history"),
                                                "question": question}, headers=headers)


def question_trace(spans):
    """The spans of the POST / request's trace."""
    done = spans.get_finished_spans()
    root = one(done, "POST /")
    return root, [s for s in done if tid(s) == tid(root)]


def test_a_question_on_the_chat_page_is_one_trace(world, spans, caplog):
    tracing.add_trace_ids_to_logs()
    caplog.set_level(logging.INFO)
    status, _, page = ask_page(world)
    assert status == "200 OK" and b"couldn&#x27;t find that" in page
    root, trace = question_trace(spans)

    assert root.parent is None and root.kind == SpanKind.SERVER
    assert root.attributes["http.route"] == "/" and root.attributes["http.response.status_code"] == 200
    assert root.attributes["enduser.id"] == PRIYA and root.attributes["pm.status"] == "answered"

    # The access check: the page asks first (Simplifier), the chatbot again (cached), all in this trace.
    allowed = sorted(by_name(trace, "access.allowed"), key=lambda s: s.start_time)
    assert parent_of(trace, allowed[0]) is root
    assert allowed[0].attributes["pm.access.cached"] is False and allowed[0].attributes["pm.access.projects"] == 2
    assert {parent_of(trace, s).name for s in allowed} == {"POST /", "chat.ask"}
    assert all(s.attributes["pm.access.cached"] for s in allowed[1:])
    calls = [s for s in trace if s.name.startswith("simplifier GET")]
    assert {s.attributes["url.template"] for s in calls} == {"pm-id-by-login/{login}",
                                                            "assigned-projects-by-PM/{pmId}"}
    assert all(s.kind == SpanKind.CLIENT and s.attributes["http.response.status_code"] == 200 for s in calls)
    assert all(parent_of(trace, s).name == "access.allowed" for s in calls)

    # The question: two Claude calls, one tool call and the answer check, all under chat.ask.
    ask = one(trace, "chat.ask")
    assert parent_of(trace, ask) is root
    claude = sorted(by_name(trace, "claude.create"), key=lambda s: s.start_time)
    tool = one(trace, "tool lookup_everything")
    check = one(trace, "chat.check_answer")
    assert all(parent_of(trace, s) is ask for s in claude + [tool, check])
    assert [s.kind for s in claude] == [SpanKind.CLIENT, SpanKind.CLIENT]
    first, second = (s.attributes for s in claude)
    assert first["gen_ai.request.model"] == MODEL and first["gen_ai.response.model"] == MODEL
    assert first["gen_ai.response.finish_reasons"] == ("tool_use",) and first["pm.tool_uses"] == 1
    assert (first["gen_ai.usage.input_tokens"], first["gen_ai.usage.output_tokens"],
            first["gen_ai.usage.cache_creation.input_tokens"]) == (1200, 80, 900)
    p_in, p_out, p_read, p_write = PRICES[MODEL]
    assert first["pm.cost_usd"] == pytest.approx((1200 * p_in + 80 * p_out + 900 * p_write) / 1e6)
    assert second["gen_ai.response.finish_reasons"] == ("end_turn",)
    assert second["gen_ai.usage.cache_read.input_tokens"] == 1100
    assert tool.attributes["gen_ai.tool.name"] == "lookup_everything" and tool.attributes["pm.tool.error"] is True
    assert tool.attributes["gen_ai.tool.call.id"] == "toolu_1" and tool.attributes["pm.tool.args"] == ("text",)
    assert check.attributes["pm.check.ok"] is True

    a = ask.attributes
    assert (a["pm.status"], a["pm.claude_requests"], a["gen_ai.usage.input_tokens"],
            a["gen_ai.usage.output_tokens"]) == ("answered", 2, 1500, 120)
    assert a["pm.cost_usd"] == pytest.approx(first["pm.cost_usd"] + second["pm.cost_usd"])
    assert a["pm.tool_calls"] == 0 and a["pm.access.projects"] == 2   # the unknown tool never ran
    assert ask.end_time - ask.start_time > 0

    # Neither the question nor the tool's argument value is on any span.
    text = all_text(trace)
    assert "Zebra-7731" not in text and "BrightWire" not in text

    # The page's log lines carry the same trace ID.
    asked = [r for r in caplog.records if r.getMessage().startswith("web asked")]
    assert asked and asked[0].trace_id == tid(root)
    summary = [r for r in caplog.records if r.getMessage().startswith("chat user=")]
    assert summary and summary[0].trace_id == tid(root) and "Zebra" not in summary[0].getMessage()


def test_a_request_with_a_traceparent_joins_the_callers_trace(world, spans):
    caller_trace, caller_span = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    ask_page(world, headers={"traceparent": f"00-{caller_trace}-{caller_span}-01"})
    root, trace = question_trace(spans)
    assert tid(root) == caller_trace and format(root.parent.span_id, "016x") == caller_span
    assert one(trace, "chat.ask")


def test_a_failed_question_marks_its_trace_without_the_message(world, spans):
    def broken(login, question, history):
        raise RuntimeError(f"model said no to {question}")
    world.holder.ask = broken
    status, _, page = ask_page(world)
    assert status == "200 OK" and b"couldn&#x27;t answer that just now" in page
    root, trace = question_trace(spans)
    assert root.status.status_code == StatusCode.ERROR and root.attributes["error.type"] == "RuntimeError"
    assert "Zebra-7731" not in all_text(trace)


def test_simplifier_down_shows_on_the_access_span(world, spans):
    world.fake.switch_off()
    acc = world.access.allowed(PRIYA)
    assert acc.problem == "unavailable"
    done = spans.get_finished_spans()
    allowed = one(done, "access.allowed")
    assert allowed.attributes["pm.access.problem"] == "unavailable"
    failed = [s for s in done if s.name.startswith("simplifier GET")]
    assert failed and all(s.status.status_code == StatusCode.ERROR for s in failed)
    assert {s.attributes["error.type"] for s in failed} == {"SimplifierUnavailable"}
    assert PRIYA not in "".join(s.name for s in failed)          # span names use the endpoint template


def test_opening_a_pdf_traces_the_access_check(world, spans):
    status, _, _ = call(world.app, "GET", "/doc/0b6a8f9e-0000-4000-8000-000000002401?page=1", PRIYA)
    assert status == "404 Not Found"
    root = one(spans.get_finished_spans(), "GET /doc/{document_id}")
    assert root.attributes["http.response.status_code"] == 404 and root.attributes["enduser.id"] == PRIYA


def test_health_and_static_files_are_not_traced(world, spans):
    assert call(world.app, "GET", "/health")[0] == "200 OK"
    assert call(world.app, "GET", "/static/chat.css")[0] == "200 OK"
    assert spans.get_finished_spans() == ()


def test_route_templates_hide_ids():
    assert route_template("/") == "/"
    assert route_template("/doc/0b6a8f9e-0000-4000-8000-000000002401") == "/doc/{document_id}"
    assert route_template("/pdf/0b6a8f9e-0000-4000-8000-000000002401/1766683800/" + "a" * 64) == \
        "/pdf/{document_id}/{expires}/{signature}"
    assert route_template("/anything/else") == "/{other}"


def test_the_json_api_returns_the_trace_id(spans):
    class Model(Scripted):
        def __init__(self):
            self.responses = [reply([_block(type="text", text="Nothing found.")], "end_turn", 10, 5)]

    from pm_advisor.chat.access import StaticAccessSource

    @contextmanager
    def service():
        yield ChatService(None, StaticAccessSource({"PM-104": ["PRJ-2401"]}), Model(), FakeEmbedder())

    body = json.dumps({"question": QUESTION}).encode()
    environ = {"REQUEST_METHOD": "POST", "PATH_INFO": "/ask", "CONTENT_TYPE": "application/json",
               "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body)}
    got = {}
    out = json.loads(b"".join(ChatApp(service, lambda env: "PM-104")(environ, lambda s, h: got.update(s=s))))
    assert got["s"] == "200 OK"
    root = one(spans.get_finished_spans(), "POST /ask")
    assert out["trace_id"] == tid(root) and root.attributes["enduser.id"] == "PM-104"


def test_json_logs_carry_the_trace_id(spans):
    log = JsonLog(enabled=False)
    assert "trace_id" not in log("outside")
    with tracing.span("work") as s:
        rec = log("inside")
    assert rec["trace_id"] == format(s.get_span_context().trace_id, "032x")


def test_log_records_outside_a_trace_say_so():
    tracing.add_trace_ids_to_logs()
    record = logging.getLogger("pm_advisor.test").makeRecord("x", logging.INFO, "f", 1, "m", (), None)
    assert record.trace_id == "-"


def test_the_log_exporter_writes_one_json_line_per_span():
    out = io.StringIO()
    provider = TracerProvider()              # its own provider, not the process-wide one
    provider.add_span_processor(SimpleSpanProcessor(tracing.JsonLineSpanExporter(out)))
    t = provider.get_tracer("test")
    with t.start_as_current_span("POST /", attributes={"enduser.id": PRIYA}):
        with t.start_as_current_span("claude.create", attributes={"gen_ai.usage.input_tokens": 12,
                                                                  "gen_ai.response.finish_reasons": ("end_turn",)}):
            pass
    child, parent = (json.loads(line) for line in out.getvalue().splitlines())
    assert (child["component"], child["event"], child["name"]) == ("trace", "span", "claude.create")
    assert child["trace_id"] == parent["trace_id"] and child["parent_id"] == parent["span_id"]
    assert "parent_id" not in parent and parent["enduser.id"] == PRIYA
    assert child["gen_ai.usage.input_tokens"] == 12 and child["gen_ai.response.finish_reasons"] == ["end_turn"]
    assert child["duration_ms"] >= 0 and child["status"] == "unset"


def test_setup_checks_its_settings():
    assert tracing.setup_tracing("t", env={}) is None                     # auto, no Application Insights
    assert tracing.setup_tracing("t", mode="off", env={}) is None
    with pytest.raises(SystemExit, match="must be one of"):
        tracing.setup_tracing("t", mode="jaeger", env={})
    with pytest.raises(SystemExit, match="APPLICATIONINSIGHTS_CONNECTION_STRING"):
        tracing.setup_tracing("t", mode="azure", env={})


def test_attribute_values_are_made_safe():
    assert tracing.clean({"a": None, "b": 1, "c": ["x", None, 2], "d": dt.date(2026, 12, 25), "e": ("y",)}) == \
        {"b": 1, "c": ["x", "2"], "d": "2026-12-25", "e": ["y"]}


def test_the_azure_exporter_signs_in_as_the_managed_identity(monkeypatch):
    pytest.importorskip("azure.monitor.opentelemetry.exporter")
    pytest.importorskip("azure.identity")
    from azure.identity import ManagedIdentityCredential
    monkeypatch.setenv("APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL", "true")
    env = {"IDENTITY_ENDPOINT": "http://localhost:42356/msi/token", "IDENTITY_HEADER": "x",
           "AZURE_CLIENT_ID": "00000000-0000-0000-0000-0000000000c1"}
    exporter = tracing._azure_exporter("InstrumentationKey=00000000-0000-0000-0000-000000000000;"
                                       "IngestionEndpoint=https://example.invalid/", env)
    assert isinstance(exporter._credential, ManagedIdentityCredential)


def test_langfuse_settings():
    """The keys are required; the server is a local Langfuse unless LANGFUSE_BASE_URL or LANGFUSE_HOST says
    otherwise. That the endpoint takes them is the stand-in Langfuse test below."""
    with pytest.raises(SystemExit, match="LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY"):
        tracing.langfuse_exporter({"LANGFUSE_PUBLIC_KEY": "pk-lf-1"})
    keys = {"LANGFUSE_PUBLIC_KEY": "pk-lf-1", "LANGFUSE_SECRET_KEY": " sk-lf-2 "}
    assert tracing.langfuse_auth(keys) == "Basic " + base64.b64encode(b"pk-lf-1:sk-lf-2").decode()
    assert tracing.langfuse_base_url(keys) == "http://localhost:3000"
    assert tracing.langfuse_base_url({"LANGFUSE_HOST": "https://cloud.langfuse.com/"}) == "https://cloud.langfuse.com"
    assert tracing.langfuse_base_url({"LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
                                      "LANGFUSE_HOST": "x"}) == "https://us.cloud.langfuse.com"


def test_langfuse_gets_a_questions_spans_with_model_tokens_cost_and_user(world, spans):
    """A question's spans through the Langfuse exporter to a stand-in Langfuse:
    each Claude call carries the gen_ai attributes Langfuse turns into a
    generation (model, tokens, cost), the asker is the trace's user, and the
    question text is not sent."""
    from .langfuse_helpers import PUBLIC, SECRET, FakeLangfuse

    status, _, _ = ask_page(world)
    assert status == "200 OK"
    root, trace = question_trace(spans)
    fake = FakeLangfuse().start()
    try:
        exporter = tracing.langfuse_exporter({"LANGFUSE_PUBLIC_KEY": PUBLIC, "LANGFUSE_SECRET_KEY": SECRET,
                                              "LANGFUSE_BASE_URL": fake.url})
        assert exporter.export(trace).name == "SUCCESS"
        got = fake.spans()
    finally:
        fake.stop()
    assert len(got) == len(trace)
    sent_root = next(s for s in got if s["name"] == "POST /")
    assert sent_root["attributes"]["user.id"] == PRIYA and sent_root["parent_id"] is None
    claude = [s["attributes"] for s in got if s["name"] == "claude.create"]
    assert [a["gen_ai.usage.input_tokens"] for a in claude] == [1200, 300]
    assert all(a["gen_ai.operation.name"] == "chat" and a["gen_ai.response.model"] == MODEL
               and a["gen_ai.usage.cost"] == a["pm.cost_usd"] > 0 for a in claude)
    assert "Zebra-7731" not in json.dumps(got)
