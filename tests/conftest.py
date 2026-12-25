"""Test fixtures: a throwaway Postgres database with the schema and sample data.

Where the database comes from:
  * PM_ADVISOR_TEST_ADMIN_DSN set (CI, Docker, a local server): a new database
    is created on that server for the run and dropped afterwards. The DSN
    needs a role that can create databases and roles.
  * Otherwise, if initdb and pg_ctl are on PATH (or under PG_BIN) and you are
    not root, a temporary cluster is started for the run.

The server needs the pgvector extension installed.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql

from pm_advisor.db.migrate import migrate
from pm_advisor.seed.load_manifest import DEFAULT_SAMPLE_DIR, load_access_csv, load_manifest, seed

SAMPLE_DIR = Path(os.environ.get("PM_ADVISOR_SAMPLE_DIR", DEFAULT_SAMPLE_DIR))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pg_tool(name: str) -> str | None:
    pg_bin = os.environ.get("PG_BIN")
    if pg_bin and (Path(pg_bin) / name).exists():
        return str(Path(pg_bin) / name)
    return shutil.which(name)


def _with_db(dsn: str, dbname: str, user: str | None = None, password: str | None = None) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    if user is None:
        netloc = parts.netloc
    else:
        netloc = f"{user}:{password}@{host}{port}" if password else f"{user}@{host}{port}"
    return urlunsplit((parts.scheme, netloc, "/" + dbname, parts.query, ""))


@pytest.fixture(scope="session")
def server_dsn():
    dsn = os.environ.get("PM_ADVISOR_TEST_ADMIN_DSN")
    if dsn:
        yield dsn
        return
    initdb, pg_ctl = _pg_tool("initdb"), _pg_tool("pg_ctl")
    if not (initdb and pg_ctl):
        pytest.skip("no PM_ADVISOR_TEST_ADMIN_DSN and no initdb/pg_ctl to start a temporary server")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("Postgres won't run as root; set PM_ADVISOR_TEST_ADMIN_DSN to a running server")
    data = Path(tempfile.mkdtemp(prefix="pm-advisor-pg-"))
    port = _free_port()
    subprocess.run([initdb, "-D", str(data), "-U", "postgres", "--auth=trust", "-E", "UTF8"],
                   check=True, capture_output=True)
    subprocess.run([pg_ctl, "-D", str(data), "-l", str(data / "log"), "-w", "start",
                    "-o", f"-p {port} -k {data} -c listen_addresses=127.0.0.1"],
                   check=True, capture_output=True)
    try:
        yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([pg_ctl, "-D", str(data), "-m", "fast", "stop"], capture_output=True)
        shutil.rmtree(data, ignore_errors=True)


@contextmanager
def fresh_database(server_dsn):
    """A new database with migrations applied and one login per service role.

    Yields {role: dsn} for pm_pipeline, pm_chatbot, pm_access, pm_review and admin, and
    drops the database and logins afterwards.
    """
    suffix = secrets.token_hex(4)
    dbname = f"pm_advisor_test_{suffix}"
    logins = {role: (f"t_{suffix}_{role}", secrets.token_urlsafe(18))
              for role in ("pm_pipeline", "pm_chatbot", "pm_access", "pm_review")}

    with psycopg.connect(server_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    admin_db_dsn = _with_db(server_dsn, dbname)
    try:
        with psycopg.connect(admin_db_dsn, autocommit=True) as conn:
            migrate(conn)
            for role, (user, password) in logins.items():
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                    sql.Identifier(user), sql.Literal(password), sql.Identifier(role)))
                conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(dbname), sql.Identifier(user)))
        dsns = {role: _with_db(server_dsn, dbname, user, password)
                for role, (user, password) in logins.items()}
        dsns["admin"] = admin_db_dsn
        yield dsns
    finally:
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            _drop_database(admin, dbname)
            for user, _ in logins.values():
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(user)))


def _drop_database(admin, dbname: str) -> None:
    """DROP ... WITH (FORCE) ends other sessions, but a non-superuser admin (like
    Azure's, and CI's second run) may only end its own. A test login's session
    can still be closing when a module's fixture tears down, so wait for those
    to finish (up to 10 seconds) before dropping."""
    for _ in range(50):
        left = admin.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                             (dbname,)).fetchone()[0]
        if not left:
            break
        time.sleep(0.2)
    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))


@pytest.fixture(scope="session")
def database(server_dsn):
    """The shared database: schema plus the sample ground truth (see seeded)."""
    with fresh_database(server_dsn) as dsns:
        yield dsns


@pytest.fixture
def empty_database(server_dsn):
    """A database of its own for one test, with the schema and no data."""
    with fresh_database(server_dsn) as dsns:
        yield dsns


@pytest.fixture(scope="session")
def seeded(database):
    with psycopg.connect(database["pm_pipeline"], autocommit=True) as conn:
        report = seed(conn, SAMPLE_DIR)
    return report


def _connect(dsn):
    conn = psycopg.connect(dsn, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def admin_conn(database):
    yield from _connect(database["admin"])


@pytest.fixture
def pipeline_conn(database, seeded):
    yield from _connect(database["pm_pipeline"])


@pytest.fixture
def chatbot_conn(database, seeded):
    yield from _connect(database["pm_chatbot"])


@pytest.fixture
def access_conn(database):
    yield from _connect(database["pm_access"])


@pytest.fixture(scope="session")
def manifest():
    return load_manifest(SAMPLE_DIR)


@pytest.fixture(scope="session")
def access_map():
    return load_access_csv(SAMPLE_DIR)


@pytest.fixture(scope="session")
def all_projects(manifest):
    return sorted(p["project_number"] for p in manifest["projects"])
