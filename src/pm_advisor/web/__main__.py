"""The chat web page from the command line.

    # On a laptop: the stand-in Simplifier, pick a sample person on a sign-in page
    pm-advisor-web serve --chatbot-dsn postgresql://<chatbot login>@localhost/pm_advisor \
        --access-dsn postgresql://<access login>@localhost/pm_advisor \
        --fake-simplifier --sign-in dev

    # In Azure Container Apps, behind Entra sign-in (Easy Auth), with the real Simplifier
    PM_ADVISOR_SIMPLIFIER_URL=... PM_ADVISOR_SIMPLIFIER_TOKEN=... PM_ADVISOR_SIMPLIFIER_API_KEY=... \
    PM_ADVISOR_WEB_SECRET=... pm-advisor-web serve --host 0.0.0.0 --sign-in easy-auth --tenant-id <tenant> \
        --pm-id endpoint --pdf-root /mnt/pdfs

--pm-id says how an Entra login becomes a Simplifier pmId, which the
Simplifier team still has to confirm: "endpoint" (their lookup endpoint,
PM_ADVISOR_SIMPLIFIER_PM_ID_LOOKUP_PATH), "table" (a login,pm_id CSV),
"same" (the pmId is the login), or "sample" (the sample people's emails).

--trace (or PM_ADVISOR_TRACE) says where each question's trace goes:
Application Insights when APPLICATIONINSIGHTS_CONNECTION_STRING is set
("auto"), Langfuse ("langfuse", with LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY
and LANGFUSE_BASE_URL), JSON lines on stdout ("log"), or nowhere ("off"); see
pm_advisor.ops.tracing. Log lines carry trace=<id> either way.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import secrets
import sys
from pathlib import Path

from pm_advisor.access.fake import API_KEY, DEFAULT_SAMPLE_DIR, TOKEN, FakeSimplifier, sample_directory
from pm_advisor.access.service import AccessService
from pm_advisor.access.simplifier import (EndpointResolver, SameAsLoginResolver, SimplifierClient, SimplifierConfig,
                                          TableResolver)
from pm_advisor.access.store import MemorySnapshotStore, PgSnapshotStore
from pm_advisor.ops.tracing import LOG_FORMAT, MODES, add_trace_ids_to_logs, setup_tracing
from pm_advisor.web.app import ChatWebApp, DocRef, FolderPdfStore
from pm_advisor.web.auth import DevSignIn, EasyAuth

LOCAL = ("127.0.0.1", "localhost", "::1")


def _connect(dsn):
    import psycopg
    return psycopg.connect(dsn, autocommit=True)


def build_access(args, people_out: dict | None = None) -> AccessService:
    if args.fake_simplifier:
        fake = FakeSimplifier().start()
        config = SimplifierConfig(fake.url, token=TOKEN, api_key=API_KEY, pm_id_lookup_path="pm-id-by-login/{login}")
        print(f"stand-in Simplifier on {fake.url}", file=sys.stderr)
    else:
        config = SimplifierConfig.from_env(os.environ)
    client = SimplifierClient(config)
    _, sample_logins, names, _ = sample_directory(args.sample_dir)
    if people_out is not None:
        people_out.update({login: names.get(pm, login) for login, pm in sample_logins.items()})
    mode = args.pm_id or ("endpoint" if args.fake_simplifier else None)
    if mode == "endpoint":
        resolver = EndpointResolver(client)
    elif mode == "table":
        if not args.pm_id_table:
            sys.exit("--pm-id table needs --pm-id-table login,pm_id CSV")
        with open(args.pm_id_table, newline="") as fh:
            resolver = TableResolver({r["login"]: r["pm_id"] for r in csv.DictReader(fh)})
    elif mode == "same":
        resolver = SameAsLoginResolver()
    elif mode == "sample":
        resolver = TableResolver(sample_logins)
    else:
        sys.exit("say how a login maps to a Simplifier pmId: --pm-id endpoint, table, same or sample")
    if args.access_dsn:
        store = PgSnapshotStore(lambda: _connect(args.access_dsn))
    elif args.sign_in == "dev":
        store = MemorySnapshotStore()
        print("saved project lists are kept in memory (no --access-dsn)", file=sys.stderr)
    else:
        sys.exit("give --access-dsn (a login in the pm_access role) so saved lists outlast a restart")
    return AccessService(client, resolver, store)


def _serve(args) -> int:
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    from pm_advisor.chat.agent import ChatService, ClaudeModel, ReplayModel
    from pm_advisor.db.session import project_scope
    from pm_advisor.search.embed import embedder_from_env

    if not args.chatbot_dsn:
        sys.exit("give --chatbot-dsn or set PM_ADVISOR_CHATBOT_DSN (a login in the pm_chatbot role)")
    people: dict[str, str] = {}
    access = build_access(args, people)
    secret = os.environ.get("PM_ADVISOR_WEB_SECRET", "").encode()
    if args.sign_in == "dev":
        if args.host not in LOCAL:
            sys.exit("--sign-in dev lets anyone pick who they are; it only listens on localhost")
        secret = secret or secrets.token_bytes(32)
        dev = DevSignIn(secret, people)
        identify, sign_in, sign_out = dev, dev.sign_in_url, dev.sign_out_url
    else:
        if len(secret) < 32:
            sys.exit("set PM_ADVISOR_WEB_SECRET (32+ characters, from Key Vault): it signs links and forms, "
                     "and every replica needs the same one")
        dev = None
        identify = EasyAuth(args.tenant_id)
        sign_in, sign_out = EasyAuth.sign_in_url, EasyAuth.sign_out_url

    if args.model == "replay":
        from pm_advisor.evals.answers import load_questions, plans
        model = ReplayModel(plans(load_questions()))
    else:
        model = ClaudeModel(args.claude_model) if args.claude_model else ClaudeModel()
    embedder = embedder_from_env(args.embedder)

    def ask(login, question, history):
        with _connect(args.chatbot_dsn) as conn:
            return ChatService(conn, access, model, embedder).ask(login, question, history)

    def documents(projects, document_id):
        with _connect(args.chatbot_dsn) as conn, project_scope(conn, projects) as scoped:
            row = scoped.execute("SELECT document_id::text, project_id, source_uri FROM api.documents "
                                 "WHERE document_id = %s", (document_id,)).fetchone()
        return DocRef(*row) if row else None

    def project_names(projects):
        with _connect(args.chatbot_dsn) as conn, project_scope(conn, projects) as scoped:
            return dict(scoped.execute("SELECT project_id, name FROM api.projects").fetchall())

    app = ChatWebApp(ask=ask, access=access, identify=identify, documents=documents,
                     pdfs=FolderPdfStore(args.pdf_root or args.sample_dir), secret=secret,
                     sign_in_url=sign_in, sign_out_url=sign_out, project_names=project_names,
                     refresh_token=os.environ.get("PM_ADVISOR_ACCESS_REFRESH_TOKEN") or None, dev=dev,
                     tz=args.tz)

    class Quiet(WSGIRequestHandler):
        def log_message(self, fmt, *a):
            pass

    with make_server(args.host, args.port, app, handler_class=Quiet) as httpd:
        where = f"http://{args.host}:{args.port}/"
        print(f"chat page on {where}" + (" (sign in at /dev/sign-in)" if dev else ""), file=sys.stderr)
        httpd.serve_forever()
    return 0


def add_access_args(p) -> None:
    p.add_argument("--access-dsn", default=os.environ.get("PM_ADVISOR_ACCESS_DSN"))
    p.add_argument("--fake-simplifier", action="store_true", help="start the stand-in Simplifier on localhost")
    p.add_argument("--pm-id", choices=["endpoint", "table", "same", "sample"])
    p.add_argument("--pm-id-table", type=Path)
    p.add_argument("--sample-dir", type=Path, default=DEFAULT_SAMPLE_DIR)


def main(argv: list[str] | None = None) -> int:
    add_trace_ids_to_logs()
    logging.basicConfig(level=os.environ.get("PM_ADVISOR_LOG_LEVEL", "INFO"), format=LOG_FORMAT)
    parser = argparse.ArgumentParser(description="PM advisor chat web page (step 7)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("serve", help="the chat page")
    add_access_args(p)
    p.add_argument("--chatbot-dsn", default=os.environ.get("PM_ADVISOR_CHATBOT_DSN"))
    p.add_argument("--sign-in", choices=["easy-auth", "dev"], required=True)
    p.add_argument("--tenant-id", default=os.environ.get("PM_ADVISOR_ENTRA_TENANT_ID"))
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--pdf-root", type=Path)
    p.add_argument("--model", choices=["claude", "replay"], default="claude")
    p.add_argument("--claude-model")
    p.add_argument("--embedder", choices=["auto", "azure", "openai", "fake"], default="auto")
    p.add_argument("--tz", default=os.environ.get("PM_ADVISOR_TZ", "America/Los_Angeles"))
    p.add_argument("--trace", choices=MODES, default=os.environ.get("PM_ADVISOR_TRACE", "auto"),
                   help="where traces go: auto (Application Insights if configured), azure, langfuse, log (stdout), off")
    p.set_defaults(func=_serve)
    args = parser.parse_args(argv)
    setup_tracing("pm-advisor-web", mode=args.trace)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
