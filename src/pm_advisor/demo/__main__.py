"""The whole PM advisor on your machine with one command.

    # Free: nothing calls Claude or any paid service
    pm-advisor-demo --admin-dsn postgresql://postgres:postgres@127.0.0.1:5433/postgres

    # Live: Claude answers any question (ANTHROPIC_API_KEY); OpenAI embeddings if OPENAI_API_KEY is set
    pm-advisor-demo --admin-dsn ... --mode live

    # Each question's trace (access check, tool calls, Claude calls, the answer check) as JSON lines here
    pm-advisor-demo --admin-dsn ... --trace log

    # The same traces in a Langfuse running locally (README: "Traces in Langfuse")
    $env:LANGFUSE_PUBLIC_KEY = "pk-lf-..."; $env:LANGFUSE_SECRET_KEY = "sk-lf-..."
    pm-advisor-demo --admin-dsn ... --trace langfuse

    # Remove the demo database and its logins
    pm-advisor-demo down --admin-dsn ...

It makes a database called pm_advisor_demo on that Postgres server (reset on
every run, or kept with --reuse), creates its logins, runs the migrations,
publishes the 39 sample PDFs from the recorded extraction answers, builds the
search index, and opens the chat page with a sign-in page listing the sample
people. The admin connection can also come from PM_ADVISOR_DEMO_ADMIN_DSN,
or just the port from --db-port or PM_ADVISOR_DB_PORT (user and password
postgres, as in docker-compose.yml).

--trace (or PM_ADVISOR_TRACE) works as for pm-advisor-web serve: "log" prints
every span of a question as one JSON line on this terminal, all with that
question's trace ID; "langfuse" sends them to Langfuse (LANGFUSE_PUBLIC_KEY,
LANGFUSE_SECRET_KEY and LANGFUSE_BASE_URL, which defaults to the local
http://localhost:3000); "azure" sends them to Application Insights
(APPLICATIONINSIGHTS_CONNECTION_STRING, pip install -e ".[azure]"); "auto"
(the default) does that only when the connection string is set; "off" sends
nothing. The question and answer text are never on a span.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import webbrowser
from wsgiref.simple_server import WSGIRequestHandler, make_server

from pm_advisor.demo.local import DEFAULT_NAME, DemoError, build_app, describe_server, setup, teardown
from pm_advisor.ops.tracing import LOG_FORMAT, MODES, add_trace_ids_to_logs, setup_tracing

LOCAL = ("127.0.0.1", "localhost", "::1")


def admin_dsn(args) -> str:
    if args.admin_dsn:
        return args.admin_dsn
    port = args.db_port or os.environ.get("PM_ADVISOR_DB_PORT") or "5433"
    return f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres"


def choose_embedder(mode: str, kind: str):
    from pm_advisor.search.embed import FakeEmbedder, embedder_from_env

    if mode == "free":
        if kind not in ("auto", "fake"):
            raise DemoError("free mode makes no paid calls, so it searches with the free test embedder; "
                            "use --mode live for --embedder openai or azure")
        return FakeEmbedder()
    if kind == "auto":
        env = os.environ
        if env.get("OPENAI_API_KEY") or all(env.get(k) for k in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY",
                                                                  "AZURE_OPENAI_EMBEDDING_DEPLOYMENT")):
            return embedder_from_env("auto")
        return FakeEmbedder()
    return embedder_from_env(kind)


def _stop(signum, frame):
    raise KeyboardInterrupt


class _Quiet(WSGIRequestHandler):
    def log_message(self, fmt, *a):
        pass


def _up(args) -> int:
    dsn = admin_dsn(args)
    if args.host not in LOCAL:
        raise DemoError("the demo lets anyone pick who they are, so it only listens on localhost")
    embedder = choose_embedder(args.mode, args.embedder)
    tracing = setup_tracing("pm-advisor-demo", mode=args.trace)
    args.trace_to = _trace_destination(args.trace) if tracing else None
    args.langfuse = check_langfuse() if args.trace_to == "langfuse" else None
    if args.mode == "live" and not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print("Note: live mode calls Claude, and ANTHROPIC_API_KEY isn't set. Set it first "
              "($env:ANTHROPIC_API_KEY = \"...\" in PowerShell), or answers will fail.", file=sys.stderr)
    try:
        httpd = make_server(args.host, args.port, None, handler_class=_Quiet)
    except OSError as exc:
        raise DemoError(f"port {args.port} is taken ({exc.strerror or exc}); pick another with --port") from exc
    with httpd:
        db = setup(dsn, name=args.database, embedder=embedder, reuse=args.reuse)
        demo = build_app(db, mode=args.mode, embedder=embedder, claude_model=args.claude_model)
        httpd.set_app(demo.app)
        url = f"http://{args.host}:{args.port}/"
        _summary(args, db, demo, url, dsn)
        if not args.no_browser:
            webbrowser.open(url + "dev/sign-in")
        signal.signal(signal.SIGTERM, _stop)          # a stop from outside ends it like Ctrl+C
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            demo.stop()
    print(f"\nStopped. The demo database {db.name} is still there: add --reuse next time to start faster, "
          f"or run 'pm-advisor-demo down' to remove it.")
    return 0


def _trace_destination(mode: str) -> str:
    if mode in ("log", "langfuse"):
        return mode
    return "azure"          # auto with a connection string, or azure


def check_langfuse(env=None, timeout: float = 5.0) -> tuple[str, str | None]:
    """Ask Langfuse whether it is up and takes the keys, before any question is
    asked: (the page that lists the traces, or the base URL; a problem or None)."""
    import json
    import urllib.error
    import urllib.request

    from pm_advisor.ops.tracing import langfuse_auth, langfuse_base_url

    base = langfuse_base_url(env)
    try:
        req = urllib.request.Request(base + "/api/public/projects", headers={"Authorization": langfuse_auth(env)})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read() or b"{}").get("data") or []
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return base, (f"Langfuse at {base} doesn't accept LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY; "
                          "copy a key pair from the project's Settings, API Keys")
        return base, f"Langfuse at {base} answered HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return base, (f"Langfuse isn't answering at {base} ({getattr(exc, 'reason', exc)}). Start it (README, "
                      "\"Traces in Langfuse\"); until then the traces are dropped")
    project = data[0].get("id") if data and isinstance(data[0], dict) else None
    return (f"{base}/project/{project}/traces" if project else base), None


def _summary(args, db, demo, url, dsn) -> None:
    line = "-" * 72
    print(line)
    if args.mode == "free":
        print("PM advisor demo, FREE mode: no call to Claude or any paid service.")
    else:
        print(f"PM advisor demo, LIVE mode: Claude answers every question on your API key "
              "(roughly 5 to 10 cents a question).")
        print("Search: " + ("the free test embedder, which matches shared words; set OPENAI_API_KEY for real "
                            "embeddings" if db.embedder.startswith("fake") else db.embedder) + ".")
    print(f"Database: {db.name} on {describe_server(dsn)}"
          + (" (reused)" if db.reused else f", {db.published} of {db.documents} sample PDFs published"))
    if db.in_review:
        print(f"  Waiting in review, so not in answers: {', '.join(db.in_review)}")
    print(f"\nChat page: {url}  (opens on the sign-in page)")
    print("Sign in as one of the sample people:")
    for p in demo.people:
        print(f"  {p.name:<15} {p.login:<36} {p.pm_id}  projects {', '.join(p.projects)}")
    print()
    if args.mode == "free":
        print("What free mode can answer: the 63 sample questions, shown as buttons on the chat page for")
        print("each person. A stand-in model follows a written plan for each one, with every figure read")
        print("from the database and checked against its cited page. Anything else you type gets a note")
        print("that free mode can't answer it. Run with --mode live to ask Claude anything.")
    else:
        print("Ask anything about the person's projects; the sample questions are on the page to start with.")
    if args.trace_to == "log":
        print("\nTracing: each question prints its spans here as JSON lines, one trace ID per question:")
        print("the page request, the access check, each tool call and Claude call (tokens and cost), and")
        print("the answer check. In free mode the Claude calls are the stand-in model's, with no tokens.")
        print("Lines can take up to 5 seconds to appear. The question and answer text are never in them.")
    elif args.trace_to == "langfuse":
        page, problem = args.langfuse
        print(f"\nTracing: each question goes to Langfuse as one trace (the POST / ones): {page}")
        print("Each Claude call is a generation there, with its model, tokens and cost (none in free mode,")
        print("where a stand-in model answers). The question and answer text are not sent.")
        if problem:
            print(f"Warning: {problem}.")
    elif args.trace_to == "azure":
        print("\nTracing: each question goes to Application Insights as one trace.")
    else:
        print("\nTracing is off; add --trace log to see each question's steps here.")
    print("\nPress Ctrl+C to stop.")
    print(line, flush=True)


def _down(args) -> int:
    teardown(admin_dsn(args), args.database)
    return 0


def main(argv: list[str] | None = None) -> int:
    add_trace_ids_to_logs()
    logging.basicConfig(level=os.environ.get("PM_ADVISOR_LOG_LEVEL", "WARNING"), format=LOG_FORMAT)
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("up", "down", "-h", "--help"):
        argv.insert(0, "up")
    parser = argparse.ArgumentParser(prog="pm-advisor-demo", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("up", "down"):
        p = sub.add_parser(name, help="set up and open the demo (the default)" if name == "up"
                           else "remove the demo database and its logins")
        p.add_argument("--admin-dsn", default=os.environ.get("PM_ADVISOR_DEMO_ADMIN_DSN"),
                       help="a Postgres login that can create databases and roles, as a URL")
        p.add_argument("--db-port", help="instead of --admin-dsn: the port of the Docker database on 127.0.0.1 "
                                         "(user and password postgres)")
        p.add_argument("--database", default=DEFAULT_NAME, help="the demo database's name (default %(default)s)")
        if name == "up":
            p.add_argument("--mode", choices=["free", "live"], default="free",
                           help="free: a stand-in model answers the sample questions; live: Claude answers")
            p.add_argument("--reuse", action="store_true", help="keep the demo database from the last run")
            p.add_argument("--embedder", choices=["auto", "fake", "openai", "azure"], default="auto",
                           help="search embeddings; auto is the free test embedder unless live mode finds "
                                "OPENAI_API_KEY or the Azure OpenAI variables")
            p.add_argument("--claude-model", help="live mode: the Claude model (default: the chatbot's)")
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--port", type=int, default=8080)
            p.add_argument("--no-browser", action="store_true", help="don't open the browser")
            p.add_argument("--trace", choices=MODES, default=os.environ.get("PM_ADVISOR_TRACE", "auto"),
                           help="where each question's trace goes: log (JSON lines here), langfuse (LANGFUSE_* "
                                "variables), azure (Application Insights), auto (Application Insights if "
                                "configured), off")
    args = parser.parse_args(argv)
    from pm_advisor.search.embed import EmbeddingError
    try:
        return _up(args) if args.command == "up" else _down(args)
    except (DemoError, EmbeddingError) as exc:
        print(f"pm-advisor-demo: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
