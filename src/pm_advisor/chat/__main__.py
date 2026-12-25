"""The chatbot from the command line: ask, score, serve.

    # Ask as a sample user (chatbot login). Claude needs `ant auth login` or ANTHROPIC_API_KEY.
    pm-advisor-chat ask --dsn postgresql://<chatbot login>@host/pm_advisor --user PM-104 \
        "What's the current value of the BrightWire contract on Harborview?"

    # Score the 63 written questions; exits 1 below the gates
    pm-advisor-chat eval --dsn ... --model claude --report chat-report.json
    pm-advisor-chat eval --dsn ... --model replay      # no API: tools, checks and grading only

    # The JSON API on localhost
    pm-advisor-chat serve --dsn ... --dev-user PM-104

    # One question with its trace printed as JSON lines (pip install -e ".[tracing]")
    pm-advisor-chat ask --trace log --dsn ... --user PM-104 "..."

--embedder must be the one the search index was built with (see
pm-advisor-search). Users and their projects come from the sample access
list until the Simplifier access service exists.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

from pm_advisor.chat.access import CsvAccessSource
from pm_advisor.chat.agent import DEFAULT_EFFORT, DEFAULT_MODEL, ChatService, ClaudeModel, ReplayModel
from pm_advisor.ops.tracing import MODES, setup_tracing
from pm_advisor.search.embed import embedder_from_env
from pm_advisor.seed.load_manifest import DEFAULT_SAMPLE_DIR, load_manifest


def _connect(dsn):
    import psycopg
    if not dsn:
        sys.exit("give --dsn or set PM_ADVISOR_CHATBOT_DSN (a login in the pm_chatbot role)")
    return psycopg.connect(dsn, autocommit=True)


def _model(args, questions=None):
    if args.model == "replay":
        from pm_advisor.evals.answers import load_questions, plans
        return ReplayModel(plans(questions or load_questions()))
    return ClaudeModel(args.claude_model, args.effort)


def _access(args):
    return CsvAccessSource(Path(args.sample_dir or DEFAULT_SAMPLE_DIR) / "manifest-csv" / "pm_access.csv")


def _ask(args) -> int:
    with _connect(args.dsn) as conn:
        service = ChatService(conn, _access(args), _model(args), embedder_from_env(args.embedder))
        answer = service.ask(args.user, args.question)
    print(answer.text)
    if args.verbose:
        print(f"\n[{answer.status}; tools {[c['tool'] for c in answer.tool_calls]}; usage {answer.usage}; "
              f"cost ${answer.cost_usd}" + (f"; trace {answer.trace_id}" if answer.trace_id else "") + "]",
              file=sys.stderr)
    return 0 if answer.status == "answered" else 1


def _eval(args) -> int:
    from pm_advisor.evals.answers import DEFAULT_QUESTIONS, load_questions, score_answers

    questions = load_questions(args.questions or DEFAULT_QUESTIONS)
    if args.only:
        wanted = set(args.only.split(","))
        questions = [q for q in questions if q["id"] in wanted]
    manifest = load_manifest(args.sample_dir or DEFAULT_SAMPLE_DIR)

    def progress(g):
        print(f"{g.qid} {'ok  ' if g.right else 'MISS'} {g.user} {g.question}"
              + ("" if g.right else f"  -> {'; '.join(g.reasons)}"), flush=True)

    with _connect(args.dsn) as conn:
        service = ChatService(conn, _access(args), _model(args, questions), embedder_from_env(args.embedder))
        score = score_answers(service, questions, manifest, on_answer=progress)
    print(score.summary())
    if args.report:
        Path(args.report).write_text(json.dumps(score.to_json(), indent=1, default=str))
    return 0 if score.passed else 1


def _serve(args) -> int:
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    from pm_advisor.chat.web import ChatApp
    from pm_advisor.review.web import fixed_identity, header_identity

    if bool(args.dev_user) == bool(args.auth_header):
        sys.exit("say who the user is: --auth-header (behind the platform's sign-in) or --dev-user (local only)")
    if args.dev_user and args.host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("--dev-user signs everyone in as one user; it only listens on localhost")
    identify = fixed_identity(args.dev_user) if args.dev_user else header_identity(args.auth_header)
    access, model, embedder = _access(args), _model(args), embedder_from_env(args.embedder)

    @contextlib.contextmanager
    def service_for_request():
        with _connect(args.dsn) as conn:
            yield ChatService(conn, access, model, embedder)

    class Quiet(WSGIRequestHandler):
        def log_message(self, fmt, *a):
            pass

    with make_server(args.host, args.port, ChatApp(service_for_request, identify), handler_class=Quiet) as httpd:
        print(f"chatbot API on http://{args.host}:{args.port}/ask", file=sys.stderr)
        httpd.serve_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PM advisor chatbot (step 6)")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_CHATBOT_DSN"))
        p.add_argument("--embedder", choices=["auto", "azure", "openai", "fake"], default="auto")
        p.add_argument("--model", choices=["claude", "replay"], default="claude")
        p.add_argument("--claude-model", default=DEFAULT_MODEL)
        p.add_argument("--effort", default=DEFAULT_EFFORT)
        p.add_argument("--sample-dir", type=Path)
        p.add_argument("--trace", choices=MODES, default=os.environ.get("PM_ADVISOR_TRACE", "auto"),
                       help="where traces go: auto (Application Insights if configured), azure, "
                            "log (JSON lines on stdout), off")

    p = sub.add_parser("ask", help="ask one question as a sample user")
    common(p)
    p.add_argument("--user", required=True, help="a user in pm_access.csv, e.g. PM-104")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("question")
    p.set_defaults(func=_ask)

    p = sub.add_parser("eval", help="score the written questions against the gates")
    common(p)
    p.add_argument("--questions", type=Path)
    p.add_argument("--only", help="comma-separated question ids")
    p.add_argument("--report", type=Path)
    p.set_defaults(func=_eval)

    p = sub.add_parser("serve", help="the JSON API")
    common(p)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--dev-user")
    p.add_argument("--auth-header")
    p.set_defaults(func=_serve)

    args = parser.parse_args(argv)
    setup_tracing("pm-advisor-chat", mode=args.trace)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
