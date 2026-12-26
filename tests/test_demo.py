"""pm-advisor-demo's settings and messages, no database needed (runs on Windows too)."""

import socket
from types import SimpleNamespace

import pytest

from pm_advisor.demo import __main__ as cli
from pm_advisor.demo.local import DemoError, setup, with_db
from pm_advisor.search.embed import FakeEmbedder


def args(**kw):
    return SimpleNamespace(**{"admin_dsn": None, "db_port": None, **kw})


def test_the_admin_connection_comes_from_the_flag_the_port_or_the_default(monkeypatch):
    monkeypatch.delenv("PM_ADVISOR_DB_PORT", raising=False)
    assert cli.admin_dsn(args()) == "postgresql://postgres:postgres@127.0.0.1:5433/postgres"
    assert cli.admin_dsn(args(db_port="5443")) == "postgresql://postgres:postgres@127.0.0.1:5443/postgres"
    monkeypatch.setenv("PM_ADVISOR_DB_PORT", "5444")
    assert cli.admin_dsn(args()).endswith(":5444/postgres")
    assert cli.admin_dsn(args(admin_dsn="postgresql://a:b@db:6000/x", db_port="1")) == "postgresql://a:b@db:6000/x"


def test_logins_reach_the_same_server():
    assert with_db("postgresql://postgres:pw@127.0.0.1:5443/postgres", "pm_advisor_demo", "u", "p") == \
        "postgresql://u:p@127.0.0.1:5443/pm_advisor_demo"


def test_free_mode_never_picks_a_paid_embedder(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert isinstance(cli.choose_embedder("free", "auto"), FakeEmbedder)
    with pytest.raises(DemoError, match="free mode"):
        cli.choose_embedder("free", "openai")
    assert not isinstance(cli.choose_embedder("live", "auto"), FakeEmbedder)
    monkeypatch.delenv("OPENAI_API_KEY")
    for k in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_EMBEDDING_DEPLOYMENT"):
        monkeypatch.delenv(k, raising=False)
    assert isinstance(cli.choose_embedder("live", "auto"), FakeEmbedder)


def test_a_server_that_is_not_there_gets_a_hint(capsys):
    with socket.socket() as s:                       # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(DemoError, match="docker compose up -d db"):
        setup(f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres", say=lambda _: None)
    assert cli.main(["down", "--db-port", str(port)]) == 2
    assert "can't connect to Postgres at 127.0.0.1:" in capsys.readouterr().err


def test_the_demo_database_name_is_checked():
    with pytest.raises(DemoError, match="lower case"):
        setup("postgresql://postgres@127.0.0.1:1/postgres", name="Robert'); DROP", say=lambda _: None)


def test_trace_takes_the_web_page_modes(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "_up", lambda args: seen.setdefault("trace", args.trace) and 0)
    monkeypatch.delenv("PM_ADVISOR_TRACE", raising=False)
    cli.main(["--trace", "log"])
    assert seen.pop("trace") == "log"
    monkeypatch.setenv("PM_ADVISOR_TRACE", "off")
    cli.main([])
    assert seen.pop("trace") == "off"
    with pytest.raises(SystemExit):
        cli.main(["--trace", "loud"])
