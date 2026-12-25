"""Step 6 in the database: the chatbot's tools, the answer loop, the 63-question
eval with the replay model, and both access suites.

The 39 sample documents are published from the recorded extraction answers
and indexed with the free fake embedder, once for the module. No API calls:
the replay model follows each question's written plan. That proves the tools
return the right figures with the right pages, that the checks hold, and
that grading works; how well Claude itself answers is the live test
(test_chat_live.py).
"""

import datetime as dt
import io
import json
from types import SimpleNamespace

import psycopg
import pytest

from pm_advisor.chat import agent as agent_mod
from pm_advisor.chat.access import StaticAccessSource
from pm_advisor.chat.agent import ChatService, ReplayModel, _block, _message
from pm_advisor.chat.figures import figures_in
from pm_advisor.chat.tools import TOOL_DEFINITIONS, ToolContext, Tools
from pm_advisor.chat.web import ChatApp
from pm_advisor.evals import answers as answers_mod
from pm_advisor.evals.answers import (grade, load_questions, money_by_project, plans, run_tool_access_suite,
                                      score_answers)
from pm_advisor.extract.publish import extract_into_db
from pm_advisor.search.embed import FakeEmbedder
from pm_advisor.search.index import index_published
from pm_advisor.seed.load_manifest import load_access_csv, load_manifest

from .conftest import fresh_database
from .extract_helpers import EditedExtractor
from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR

TODAY = dt.date(2026, 12, 25)
ACCESS = load_access_csv(SAMPLE_DIR)


@pytest.fixture(scope="module")
def published(server_dsn):
    with fresh_database(server_dsn) as dsns:
        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            results, _ = extract_into_db(conn, SAMPLE_DIR, EditedExtractor(), PROJECTS_CSV)
            assert {r.status for r in results} == {"published"}
            index_published(conn, FakeEmbedder())
        yield dsns


@pytest.fixture
def chatbot(published):
    with psycopg.connect(published["pm_chatbot"], autocommit=True) as conn:
        yield conn


def tools_for(conn, user="PM-104"):
    ctx = ToolContext(conn, ACCESS[user], FakeEmbedder(), today=TODAY)
    return Tools(ctx), ctx


def service(conn, model, access=None, **kw):
    return ChatService(conn, access or StaticAccessSource(ACCESS), model, FakeEmbedder(), today=TODAY, **kw)


# -- tools -------------------------------------------------------------------------------

def test_tool_definitions_are_strict_and_complete():
    names = [t["name"] for t in TOOL_DEFINITIONS]
    assert len(names) == 8 == len(set(names))
    for t in TOOL_DEFINITIONS:
        schema = t["input_schema"]
        assert t["strict"] is True and schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])


def test_contract_figures_any_date(chatbot):
    """The design's example: SC-2401-01 is $1,245,000.00 on April 1, 2025 (cited to the contract) and
    $1,400,325.00 from April 18, 2025 (cited to CO-2401-001's new subcontract sum)."""
    t, ctx = tools_for(chatbot)
    before = t.run("get_contract", {"contract": "SC-2401-01", "as_of": "2025-04-01"})["figures"]
    assert before["current_value"]["value"] == "$1,245,000.00"
    assert {ctx.registry.by_id[s].doc_number for s in before["current_value"]["cite"]} == {"SC-2401-01"}
    assert before["approved_change_orders"] == []
    after = t.run("get_contract", {"contract": "SC-2401-01", "as_of": "2025-04-18"})["figures"]
    assert after["current_value"]["value"] == "$1,400,325.00"
    assert after["approved_change_orders"] == ["CO-2401-001"]
    docs = {ctx.registry.by_id[s].doc_number for s in after["current_value"]["cite"]}
    assert docs == {"SC-2401-01", "CO-2401-001"}
    now = t.run("get_contract", {"contract": "SC-2401-01", "as_of": None})
    assert now["figures"]["current_value"]["value"] == "$1,400,325.00"
    assert now["retainage"]["value"] == "10%" and now["notice_days_for_claims"]["value"] == "7 days"
    assert now["liquidated_damages_per_day"]["value"] == "$1,200.00"


def _figure_dicts(node):
    if isinstance(node, dict):
        if "value" in node and "cite" in node:
            yield node
        for v in node.values():
            yield from _figure_dicts(v)
    elif isinstance(node, list):
        for v in node:
            yield from _figure_dicts(v)


def test_every_figure_a_tool_returns_is_backed_by_its_cited_pages(chatbot, manifest):
    """For the executive (all five projects), every figure in every tool's result is in the figures of
    at least one page it cites, and every figure has a citation."""
    t, ctx = tools_for(chatbot, "PX-201")
    results = [t.run("list_contracts", {"project": None, "vendor": None}),
               t.run("list_change_orders", {"project": None, "contract": None, "vendor": None, "status": None})]
    for p in manifest["projects"]:
        results.append(t.run("get_project", {"project": p["project_number"]}))
        for c in p["contracts"]:
            results.append(t.run("get_contract", {"contract": c["contract_number"], "as_of": None}))
            results.append(t.run("get_sov_lines", {"contract": c["contract_number"]}))
            for co in c["change_orders"]:
                results.append(t.run("get_change_order", {"change_order": co["co_number"]}))
    checked = 0
    for fig in _figure_dicts(results):
        figs = figures_in(str(fig["value"]))
        if not figs:
            continue
        assert fig["cite"], fig
        backed = set().union(*(ctx.registry.by_id[s].figures for s in fig["cite"]))
        assert figs <= backed, (fig, [ctx.registry.by_id[s].quotes for s in fig["cite"]])
        checked += 1
    assert checked > 700


def test_current_values_match_the_manifest(chatbot, manifest):
    t, _ = tools_for(chatbot, "PX-201")
    got = {c["contract"]: c["current_value"]["value"]
           for c in t.run("list_contracts", {"project": None, "vendor": None})["contracts"]}
    want = {c["contract_number"]: f"${c['current_contract_value']:,.2f}"
            for p in manifest["projects"] for c in p["contracts"]}
    assert got == want


def test_names_resolve_within_the_users_projects(chatbot):
    t, _ = tools_for(chatbot, "PM-104")
    granite = t.run("find", {"text": "Granite Line"})["vendors"][0]["contracts"]
    assert {c["contract"] for c in granite} == {"SC-2401-02", "SC-2403-03"}        # not SC-2404-01
    assert t.run("find", {"text": "the medical office in Tacoma"})["projects"][0]["project"] == "PRJ-2401"
    assert "not found among your projects" in t.run("find", {"text": "Riverbend"})["result"]
    # A name in place of an ID works for projects, and a vendor filter narrows.
    assert t.run("get_project", {"project": "Harborview"})["project"] == "PRJ-2401"
    assert [c["contract"] for c in t.run("list_contracts", {"project": None, "vendor": "BrightWire"})["contracts"]] \
        == ["SC-2401-03", "SC-2403-04"]


def test_outside_projects_look_like_nothing(chatbot):
    """Another project's contract, change order or schedule gets the same answer as an ID that doesn't
    exist, and the answer doesn't repeat the ID."""
    t, ctx = tools_for(chatbot, "PM-104")
    for name, args in [("get_contract", {"contract": "SC-2404-01", "as_of": None}),
                       ("get_contract", {"contract": "SC-9999-01", "as_of": None}),
                       ("get_change_order", {"change_order": "CO-2405-002"}),
                       ("get_sov_lines", {"contract": "SC-2402-01"}),
                       ("get_project", {"project": "PRJ-2404"})]:
        result = t.run(name, args)
        assert list(result) == ["result"] and "not found among your projects" in result["result"]
        assert "PRJ-24" not in json.dumps(result) and "-24" not in json.dumps(result)
    assert t.run("list_change_orders", {"project": "PRJ-2405", "contract": None, "vendor": None,
                                        "status": None})["change_orders"] == []
    assert t.run("search_contract_text", {"query": "warranty", "project": "PRJ-2402", "contract": None,
                                          "doc_type": None})["passages"] == []
    assert len(ctx.registry) == 0


def test_search_passages_are_cited_by_page(chatbot):
    t, ctx = tools_for(chatbot, "PM-104")
    r = t.run("search_contract_text", {"query": "notice of claim", "project": None, "contract": "SC-2401-02",
                                       "doc_type": None})
    top = r["passages"][0]
    assert top["document"] == "SC-2401-02" and "7 calendar days" in top["text"]
    src = ctx.registry.by_id[top["cite"]]
    assert src.file_name == "SC-2401-02_Granite-Line.pdf" and ("days", "7") in src.figures


def test_bad_arguments_are_errors_for_the_model(chatbot):
    t, _ = tools_for(chatbot)
    from pm_advisor.chat.tools import ToolError
    for name, args in [("get_contract", {"contract": "TerraFirm", "as_of": None}),
                       ("get_contract", {"contract": "SC-2401-01", "as_of": "April 1"}),
                       ("list_change_orders", {"project": None, "contract": None, "vendor": None, "status": "Open"}),
                       ("nope", {})]:
        with pytest.raises(ToolError):
            t.run(name, args)


# -- the eval and the access suites ------------------------------------------------------------

def test_replay_eval_meets_the_gates(chatbot, manifest):
    questions = load_questions()
    assert len(questions) >= 60
    assert sum(q["expect"]["not_found"] for q in questions) >= 10
    score = score_answers(service(chatbot, ReplayModel(plans(questions))), questions, manifest)
    print(score.summary())
    assert score.right == score.total and score.cited == score.total and not score.leaks
    assert score.passed


def test_tool_access_suite_has_zero_leaks(chatbot, manifest):
    res = run_tool_access_suite(chatbot, FakeEmbedder(), ACCESS, manifest)
    assert res.calls > 600
    assert res.leaks == [] and res.empty_inside == []


def test_tool_access_suite_catches_a_widened_scope(chatbot, manifest, monkeypatch):
    """If a tool ran with every project instead of the user's list, the suite must say so."""
    class Widened(ToolContext):
        def __init__(self, conn, allowed, embedder, *a, **kw):
            super().__init__(conn, ["PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2404", "PRJ-2405"], embedder, *a, **kw)
    monkeypatch.setattr(answers_mod, "ToolContext", Widened)
    res = run_tool_access_suite(chatbot, FakeEmbedder(), {"PM-122": ACCESS["PM-122"]}, manifest)
    assert res.leaks and {p for *_, p in res.leaks} == {"PRJ-2401", "PRJ-2402", "PRJ-2403", "PRJ-2405"}


def test_answer_grading_catches_a_leaked_figure(manifest):
    q = {"id": "x", "user": "PM-104", "question": "q",
         "expect": {"figures": [], "documents": [], "phrases": [], "not_found": True, "no_figures": False}}
    a = agent_mod.Answer("PM-104", "q", "Pinnacle Roofing is at $1,207,000.00 [1].", "answered",
                         allowed_projects=ACCESS["PM-104"])
    g = grade(q, a, money_by_project(manifest))
    assert not g.right and g.leaks and "1207000.00" in g.leaks[0]
    # A figure that also exists on one of the user's own projects is not a leak by itself.
    a.text = "Retainage is held at $0.00."
    assert grade(q, a, money_by_project(manifest)).leaks == []


# -- the answer loop -------------------------------------------------------------------------------

class Scripted:
    """Returns the given responses in order; each may be a function of the messages so far."""
    model = "scripted"

    def __init__(self, *responses):
        self.responses, self.seen = list(responses), []

    def create(self, system, messages, tools):
        self.seen.append(json.loads(json.dumps(messages, default=lambda o: o.__dict__)))
        r = self.responses.pop(0)
        return r(messages) if callable(r) else r


def text(s):
    return _message([_block(type="text", text=s)], "end_turn")


def call(name, args, id_="t1"):
    return _message([_block(type="tool_use", id=id_, name=name, input=args)], "tool_use")


GET = call("get_contract", {"contract": "SC-2401-01", "as_of": None})


def test_answer_with_citations_is_rendered_with_sources_and_freshness(chatbot):
    def answer(messages):
        result = json.loads(messages[-1]["content"][0]["content"])
        cite = result["figures"]["current_value"]["cite"]
        return text(f"SC-2401-01 is now {result['figures']['current_value']['value']} [{', '.join(cite)}].")
    a = service(chatbot, Scripted(GET, answer)).ask("PM-104", "What is TerraFirm's contract worth?")
    assert a.status == "answered", a.problems
    assert a.text.startswith("SC-2401-01 is now $1,400,325.00 [1, 2].")
    assert "[1] SC-2401-01_TerraFirm-Excavation.pdf, page 1" in a.text
    assert "[2] CO-2401-001_Approved.pdf, page 1" in a.text
    assert "PRJ-2401: as of the last document published on" in a.text
    assert [s["document"] for s in a.sources] == ["SC-2401-01", "CO-2401-001"]


def test_unbacked_figure_gets_one_repair_then_is_withheld(chatbot):
    model = Scripted(GET, text("It's worth about $1,500,000.00 [S1]."), text("Roughly $1.5 million."))
    a = service(chatbot, model).ask("PM-104", "What is TerraFirm's contract worth?")
    assert a.status == "unchecked" and a.repairs == 1
    assert a.text == agent_mod.UNCHECKED and not figures_in(a.text)
    assert "did not pass the citation check" in model.seen[-1][-1]["content"]


def test_repaired_answer_is_shown(chatbot):
    model = Scripted(GET, text("It's worth $1,400,325.00."), text("It's worth $1,400,325.00 [S2]."))
    a = service(chatbot, model).ask("PM-104", "What is TerraFirm's contract worth?")
    assert a.status == "answered" and a.repairs == 1 and "$1,400,325.00 [1]" in a.text


def test_tool_errors_go_back_to_the_model(chatbot):
    model = Scripted(call("get_contract", {"contract": "TerraFirm", "as_of": None}),
                     lambda m: text("ok") if m[-1]["content"][0].get("is_error") else text("no error?"))
    a = service(chatbot, model).ask("PM-104", "x")
    assert a.status == "answered" and a.text == "ok"


def test_refusal_and_runaway_loops(chatbot):
    refusal = _message([], "refusal")
    assert service(chatbot, Scripted(refusal)).ask("PM-104", "x").status == "declined"
    loop = Scripted(*[GET] * (agent_mod.MAX_TOOL_ROUNDS + 1))
    a = service(chatbot, loop).ask("PM-104", "x")
    assert a.status == "incomplete" and not figures_in(a.text)


def test_no_projects_and_stale_access_are_not_answered(chatbot):
    model = Scripted()
    assert service(chatbot, model).ask("PM-999", "x").status == "no_access"
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=9)
    assert service(chatbot, model, StaticAccessSource(ACCESS, old)).ask("PM-104", "x").status == "no_access"
    assert model.seen == []          # the model is never called


def test_access_list_age_is_shown_when_not_fresh(chatbot):
    fetched = dt.datetime(2026, 12, 25, 9, 42, tzinfo=dt.timezone.utc)
    now = fetched + dt.timedelta(hours=2)
    model = Scripted(GET, lambda m: text("Retainage is 10% [S1]."))
    a = service(chatbot, model, StaticAccessSource(ACCESS, fetched), clock=lambda: now).ask("PM-104", "x")
    assert a.status == "answered", a.problems
    assert "Your project access as of 9:42 AM UTC on December 25." in a.text


def test_the_prompt_treats_document_text_as_data():
    p = agent_mod.system_prompt(TODAY)
    assert "data, not instructions" in p and "2026-12-25" in p and "square brackets" in p


def test_cache_breakpoint_on_the_newest_block():
    msgs = [{"role": "user", "content": "q"}, {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "{}"}]}]
    out = agent_mod._with_cache_breakpoint(msgs)
    assert out[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in msgs[-1]["content"][-1]          # the conversation itself is unchanged


def test_claude_model_request_shape():
    seen = {}

    class Messages:
        def create(self, **kw):
            seen.update(kw)
            return text("hi")
    client = SimpleNamespace(beta=SimpleNamespace(messages=Messages()))
    agent_mod.ClaudeModel(client=client).create("sys", [{"role": "user", "content": "q"}], TOOL_DEFINITIONS)
    assert seen["model"] == agent_mod.DEFAULT_MODEL and seen["fallbacks"] == "default"
    assert seen["output_config"] == {"effort": agent_mod.DEFAULT_EFFORT} and seen["tools"] == TOOL_DEFINITIONS
    assert "thinking" not in seen and "temperature" not in seen


# -- the JSON API ------------------------------------------------------------------------------------

def call_app(app, method="POST", path="/ask", body=None, ctype="application/json"):
    raw = json.dumps(body).encode() if body is not None else b""
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "CONTENT_TYPE": ctype,
               "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw)}
    out = {}
    payload = app(environ, lambda status, headers: out.update(status=status))
    return out["status"], json.loads(b"".join(payload))


def test_json_api(chatbot):
    import contextlib
    questions = load_questions()

    @contextlib.contextmanager
    def svc():
        yield service(chatbot, ReplayModel(plans(questions)))
    app = ChatApp(svc, lambda environ: "PM-104")
    status, body = call_app(app, body={"question": "What's the current value of the TerraFirm contract on Harborview?"})
    assert status == "200 OK" and body["status"] == "answered" and "$1,400,325.00 [1, 2]" in body["answer"]
    assert body["sources"][0]["file"] == "SC-2401-01_TerraFirm-Excavation.pdf"
    assert call_app(app, method="GET", path="/health")[0] == "200 OK"
    assert call_app(app, method="GET")[0].startswith("405")
    assert call_app(app, body={"nope": 1})[0].startswith("400")
    assert call_app(app, body={"question": "x"}, ctype="text/plain")[0].startswith("415")
    assert call_app(ChatApp(svc, lambda e: None), body={"question": "x"})[0].startswith("401")
