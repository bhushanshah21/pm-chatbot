import shutil

import psycopg
import pytest

from pm_advisor.db.migrate import DEFAULT_DIR, MigrationError, migrate, migration_files

PM_TABLES = {
    # nine business tables
    "projects", "project_milestones", "budget_lines", "vendors", "contracts",
    "sov_lines", "change_orders", "co_line_items", "co_status_events",
    # four pipeline tables
    "documents", "ingest_runs", "chunks", "field_provenance",
    # access service
    "access_snapshots",
    # review screen
    "review_actions", "review_corrections", "ground_truth",
}


def test_all_migrations_applied(admin_conn):
    applied = [r[0] for r in admin_conn.execute(
        "SELECT version FROM public.schema_migrations ORDER BY version")]
    assert applied == [p.name for p in migration_files()]


def test_rerun_is_a_no_op(admin_conn):
    assert migrate(admin_conn) == []


def test_edited_migration_is_refused(admin_conn, tmp_path):
    for p in migration_files():
        shutil.copy(p, tmp_path / p.name)
    last = sorted(tmp_path.glob("*.sql"))[-1]
    last.write_text(last.read_text() + "\n-- edited\n")
    with pytest.raises(MigrationError, match="changed after it was applied"):
        migrate(admin_conn, tmp_path)


def test_expected_tables_exist(admin_conn):
    tables = {r[0] for r in admin_conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'pm'")}
    assert tables == PM_TABLES


def test_rls_enabled_and_forced_on_every_table(admin_conn):
    rows = admin_conn.execute(
        """
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, pg_get_userbyid(c.relowner)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'pm' AND c.relkind = 'r'
        """).fetchall()
    assert {r[0] for r in rows} == PM_TABLES
    for name, enabled, forced, owner in rows:
        assert enabled and forced, f"RLS not enabled and forced on pm.{name}"
        assert owner == "pm_owner", f"pm.{name} owned by {owner}"


def test_api_views_owned_by_pm_owner(admin_conn):
    rows = admin_conn.execute(
        """
        SELECT c.relname, pg_get_userbyid(c.relowner)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'api' AND c.relkind = 'v'
        """).fetchall()
    assert rows
    assert all(owner == "pm_owner" for _, owner in rows)


def test_chatbot_role_has_no_table_privileges(admin_conn):
    rows = admin_conn.execute(
        """
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'pm' AND c.relkind = 'r'
          AND has_table_privilege('pm_chatbot', c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE')
        """).fetchall()
    assert rows == []
    assert not admin_conn.execute("SELECT has_schema_privilege('pm_chatbot', 'pm', 'USAGE')").fetchone()[0]


def test_chatbot_has_select_only_on_api(admin_conn):
    rows = admin_conn.execute(
        """
        SELECT c.relname,
               has_table_privilege('pm_chatbot', c.oid, 'SELECT'),
               has_table_privilege('pm_chatbot', c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'api' AND c.relkind = 'v'
        """).fetchall()
    assert len(rows) == 13
    for name, can_select, can_write in rows:
        assert can_select, name
        assert not can_write, name
