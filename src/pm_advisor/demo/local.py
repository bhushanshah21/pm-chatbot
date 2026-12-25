"""Set up and run the local demo.

setup() makes a database of its own on a Postgres server you give it (the
Docker one from docker-compose.yml), with the migrations, one login per
service role, the 39 sample PDFs read, checked and published from the
recorded extraction answers (no Claude call) and the search index built.
build_app() then puts the chat page on it: the stand-in Simplifier, a sign-in
page listing the sample people, and either the free stand-in model or Claude.

The demo database carries a comment that says the demo made it, so a rerun
can reset it, and a database the demo didn't make is never dropped.
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql

from pm_advisor.db.migrate import migrate
from pm_advisor.seed.load_manifest import DEFAULT_SAMPLE_DIR

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_FIXTURES = ROOT / "testdata" / "extraction-fixtures"
DEFAULT_NAME = "pm_advisor_demo"
ROLES = ("pm_pipeline", "pm_chatbot", "pm_access")
MARK = "pm-advisor-demo"
SETTING_UP, READY = f"{MARK}: setting up", f"{MARK}: ready"
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")

FREE_NOTICE = ("Free demo: a stand-in model answers only the sample questions listed under the question box, "
               "with every figure read from the database. Nothing calls Claude. Run the demo with --mode live "
               "to ask Claude anything.")
LIVE_NOTICE = "Live demo: Claude answers each question, billed to your Anthropic API key."
FREE_ONLY = ("The free demo can only answer the sample questions listed under the question box, because a "
             "stand-in model answers instead of Claude. Pick one of those, or run the demo with --mode live "
             "to have Claude answer anything.")


class DemoError(Exception):
    """Something the person running the demo can fix; the message says how."""


@dataclass
class DemoDatabase:
    name: str
    dsns: dict[str, str]                  # pm_pipeline, pm_chatbot, pm_access and admin
    reused: bool = False
    published: int = 0
    documents: int = 0
    in_review: list[str] = field(default_factory=list)
    new_chunks: int = 0
    embedder: str = "fake"


def login_name(name: str, role: str) -> str:
    return f"{name}_{role.removeprefix('pm_')}"


def with_db(dsn: str, dbname: str, user: str | None = None, password: str | None = None) -> str:
    """The same server as dsn, another database, and optionally another login."""
    parts = urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres"):
        raise DemoError("give the admin connection as a URL, like "
                        "postgresql://postgres:postgres@127.0.0.1:5433/postgres")
    host = parts.hostname or "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    netloc = parts.netloc if user is None else (f"{user}:{password}@{host}{port}" if password else f"{user}@{host}{port}")
    return urlunsplit((parts.scheme, netloc, "/" + dbname, parts.query, ""))


def describe_server(dsn: str) -> str:
    parts = urlsplit(dsn)
    return f"{parts.hostname or '127.0.0.1'}:{parts.port or 5432}"


def _connect_admin(admin_dsn: str):
    try:
        return psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10)
    except psycopg.OperationalError as exc:
        raise DemoError(f"can't connect to Postgres at {describe_server(admin_dsn)}: {_first_line(exc)}\n"
                        "Is the Docker database running (docker compose up -d db), and are the port, user "
                        "and password in --admin-dsn right?") from exc


def _first_line(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def database_state(admin, name: str) -> str | None:
    """None if there is no such database, else its comment ('' when it has none)."""
    row = admin.execute("SELECT coalesce(shobj_description(oid, 'pg_database'), '') FROM pg_database "
                        "WHERE datname = %s", (name,)).fetchone()
    return None if row is None else row[0]


def _check_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise DemoError("the demo database name must be lower case letters, digits and _, starting with a "
                        "letter, at most 41 characters")


def _check_ours(state: str | None, name: str) -> None:
    if state is not None and not state.startswith(MARK):
        raise DemoError(f"there is already a database called {name} that this demo didn't make, so it won't "
                        "touch it. Pick another name with --database.")


def _drop_database(admin, name: str) -> None:
    """Wait a few seconds for other sessions to close (a non-superuser admin
    can only end its own), then drop."""
    for _ in range(25):
        left = admin.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                             (name,)).fetchone()[0]
        if not left:
            break
        time.sleep(0.2)
    try:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    except psycopg.Error as exc:
        raise DemoError(f"can't reset {name}: {_first_line(exc)}\nIf the demo is still running in another "
                        "window, stop it there (Ctrl+C) and run this again.") from exc


def _drop_logins(admin, name: str) -> None:
    for role in ROLES:
        try:
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login_name(name, role))))
        except psycopg.Error as exc:
            raise DemoError(f"can't remove the demo login {login_name(name, role)}: {_first_line(exc)}") from exc


def _logins_exist(admin, name: str) -> bool:
    wanted = [login_name(name, r) for r in ROLES]
    n = admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)", (wanted,)).fetchone()[0]
    return n == len(wanted)


def _comment(admin, name: str, text: str) -> None:
    admin.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(name), sql.Literal(text)))


def setup(admin_dsn: str, *, name: str = DEFAULT_NAME, embedder=None, reuse: bool = False,
          sample_dir: Path = DEFAULT_SAMPLE_DIR, fixtures: Path = DEFAULT_FIXTURES,
          say: Callable[[str], None] = print) -> DemoDatabase:
    """Make (or, with reuse, keep) the demo database and return a login for each role.

    Every run gives the logins new random passwords, so none is ever written
    down. embedder builds the search index (the free FakeEmbedder by default);
    on a reused database only what changed is indexed again."""
    from pm_advisor.extract.client import FixtureExtractor
    from pm_advisor.extract.publish import extract_into_db
    from pm_advisor.search.embed import FakeEmbedder
    from pm_advisor.search.index import index_published

    _check_name(name)
    embedder = embedder or FakeEmbedder()
    if not (Path(fixtures) / "SC-2401-01_TerraFirm-Excavation.json").exists():
        raise DemoError(f"the recorded extraction answers aren't in {fixtures}")
    with _connect_admin(admin_dsn) as admin:
        if not admin.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone():
            raise DemoError(f"the Postgres server at {describe_server(admin_dsn)} doesn't have the pgvector "
                            "extension. Use the pgvector/pgvector:pg16 image from docker-compose.yml.")
        state = database_state(admin, name)
        _check_ours(state, name)
        reused = bool(reuse and state == READY and _logins_exist(admin, name))
        if not reused:
            if state is not None:
                say(f"Resetting the demo database {name}")
                _drop_database(admin, name)
            _drop_logins(admin, name)
            say(f"Creating the demo database {name} on {describe_server(admin_dsn)}")
            try:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            except psycopg.Error as exc:
                raise DemoError(f"can't create the database {name}: {_first_line(exc)}\nThe admin login needs "
                                "to be allowed to create databases and roles (the Docker postgres user is).") from exc
            _comment(admin, name, SETTING_UP)
        else:
            say(f"Reusing the demo database {name} on {describe_server(admin_dsn)}")

        admin_db = with_db(admin_dsn, name)
        with psycopg.connect(admin_db, autocommit=True) as conn:
            applied = migrate(conn)
            if not reused:
                say(f"Applied {len(applied)} migrations")
            passwords = {role: secrets.token_urlsafe(18) for role in ROLES}
            for role in ROLES:
                login = sql.Identifier(login_name(name, role))
                if reused:
                    conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(login, sql.Literal(passwords[role])))
                else:
                    conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                        login, sql.Literal(passwords[role]), sql.Identifier(role)))
                    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(name), login))
        dsns = {role: with_db(admin_dsn, name, login_name(name, role), passwords[role]) for role in ROLES}
        dsns["admin"] = admin_db
        db = DemoDatabase(name, dsns, reused=reused, embedder=getattr(embedder, "model", type(embedder).__name__))

        with psycopg.connect(dsns["pm_pipeline"], autocommit=True) as conn:
            if not reused:
                say("Reading, checking and publishing the 39 sample PDFs from the recorded answers (no Claude call)")
                results, _ = extract_into_db(conn, Path(sample_dir), FixtureExtractor(fixtures),
                                             Path(sample_dir) / "manifest-csv" / "projects.csv")
                db.documents = len(results)
                db.published = sum(r.status == "published" for r in results)
                db.in_review = sorted(r.doc.rel_path for r in results if r.status != "published")
                if not db.published:
                    raise DemoError(
                        "none of the sample PDFs could be published. On Windows this usually means Git rewrote "
                        "their line endings in an older clone; see 'Run the tests' in README.md for the "
                        "one-time fix.")
                say(f"Published {db.published} of {db.documents} documents"
                    + (f"; {len(db.in_review)} wait in review" if db.in_review else ""))
            say(f"Building the search index ({db.embedder})")
            report = index_published(conn, embedder)
            db.new_chunks = report.chunks
            if report.failed:
                raise DemoError(f"the search index failed for {len(report.failed)} documents: {report.failed[0][1]}")
        if not reused:
            _comment(admin, name, READY)
    return db


def teardown(admin_dsn: str, name: str = DEFAULT_NAME, say: Callable[[str], None] = print) -> bool:
    """Drop the demo database and its logins. False when there was nothing to drop."""
    _check_name(name)
    with _connect_admin(admin_dsn) as admin:
        state = database_state(admin, name)
        _check_ours(state, name)
        if state is not None:
            _drop_database(admin, name)
        had_logins = admin.execute("SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)",
                                   ([login_name(name, r) for r in ROLES],)).fetchone()[0]
        _drop_logins(admin, name)
    if state is None and not had_logins:
        say(f"There is no demo database {name} to remove")
        return False
    say(f"Removed the demo database {name} and its logins")
    return True


# -- the chat page -------------------------------------------------------------------------------

@dataclass
class Person:
    login: str
    name: str
    pm_id: str
    projects: list[str]
    questions: list[str]


@dataclass
class DemoApp:
    app: object
    people: list[Person]
    stop: Callable[[], None]


def people(sample_dir: Path = DEFAULT_SAMPLE_DIR, questions: list[dict] | None = None) -> list[Person]:
    from pm_advisor.access.fake import sample_directory
    from pm_advisor.evals.answers import load_questions

    access, logins, names, _ = sample_directory(Path(sample_dir))
    questions = load_questions() if questions is None else questions
    out = []
    for login, pm in logins.items():
        asked = list(dict.fromkeys(q["question"] for q in questions if q["user"] == pm))
        out.append(Person(login, names.get(pm, login), pm, sorted(access.get(pm, [])), asked))
    return sorted(out, key=lambda p: p.pm_id)


def build_app(db: DemoDatabase, *, mode: str = "free", embedder=None, sample_dir: Path = DEFAULT_SAMPLE_DIR,
              claude_model: str | None = None, model=None, secret: bytes | None = None,
              tz: str = "America/Los_Angeles") -> DemoApp:
    """The chat page on the demo database, with the stand-in Simplifier and the
    sign-in page that lists the sample people. mode free: the stand-in model,
    which follows written plans for the 63 sample questions; live: Claude.
    embedder must be the one the index was built with."""
    from pm_advisor.access.fake import API_KEY, TOKEN, FakeSimplifier
    from pm_advisor.access.service import AccessService
    from pm_advisor.access.simplifier import EndpointResolver, SimplifierClient, SimplifierConfig
    from pm_advisor.access.store import PgSnapshotStore
    from pm_advisor.chat.agent import ChatService, ClaudeModel, ReplayModel
    from pm_advisor.db.session import project_scope
    from pm_advisor.evals.answers import load_questions, plans
    from pm_advisor.search.embed import FakeEmbedder
    from pm_advisor.web.app import ChatWebApp, DocRef, FolderPdfStore
    from pm_advisor.web.auth import DevSignIn

    if mode not in ("free", "live"):
        raise ValueError(mode)
    embedder = embedder or FakeEmbedder()
    questions = load_questions()
    who = people(sample_dir, questions)
    if model is None:
        model = (ReplayModel(plans(questions), unknown=FREE_ONLY) if mode == "free"
                 else ClaudeModel(claude_model) if claude_model else ClaudeModel())

    fake = FakeSimplifier().start()
    client = SimplifierClient(SimplifierConfig(fake.url, token=TOKEN, api_key=API_KEY,
                                               pm_id_lookup_path="pm-id-by-login/{login}"))
    chatbot_dsn, access_dsn = db.dsns["pm_chatbot"], db.dsns["pm_access"]
    store = PgSnapshotStore(lambda: psycopg.connect(access_dsn, autocommit=True))
    access = AccessService(client, EndpointResolver(client), store)

    def ask(login, question, history):
        with psycopg.connect(chatbot_dsn, autocommit=True) as conn:
            return ChatService(conn, access, model, embedder).ask(login, question, history)

    def documents(projects, document_id):
        with psycopg.connect(chatbot_dsn, autocommit=True) as conn, project_scope(conn, projects) as scoped:
            row = scoped.execute("SELECT document_id::text, project_id, source_uri FROM api.documents "
                                 "WHERE document_id = %s", (document_id,)).fetchone()
        return DocRef(*row) if row else None

    def project_names(projects):
        with psycopg.connect(chatbot_dsn, autocommit=True) as conn, project_scope(conn, projects) as scoped:
            return dict(scoped.execute("SELECT project_id, name FROM api.projects").fetchall())

    by_login = {p.login: p.questions for p in who}

    def suggestions(identity):
        return by_login.get(identity.login, [])

    secret = secret or secrets.token_bytes(32)
    dev = DevSignIn(secret, {p.login: p.name for p in who})
    app = ChatWebApp(ask=ask, access=access, identify=dev, documents=documents, pdfs=FolderPdfStore(Path(sample_dir)),
                     secret=secret, sign_in_url=dev.sign_in_url, sign_out_url=dev.sign_out_url,
                     project_names=project_names, dev=dev, tz=tz,
                     notice=FREE_NOTICE if mode == "free" else LIVE_NOTICE, suggestions=suggestions,
                     suggestions_title=("Questions the free demo can answer" if mode == "free"
                                        else "Sample questions to try"))
    return DemoApp(app, who, fake.stop)
