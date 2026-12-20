"""Apply the SQL migrations in db/migrations in order.

Each file runs in its own transaction and is recorded in
public.schema_migrations with a checksum. A file that was already applied and
has since changed stops the run: write a new migration instead of editing an
old one.

Usage:
    pm-advisor-migrate --dsn "postgresql://admin@host/pm_advisor"
    PM_ADVISOR_ADMIN_DSN=... pm-advisor-migrate
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

import psycopg

DEFAULT_DIR = Path(__file__).resolve().parents[3] / "db" / "migrations"


class MigrationError(RuntimeError):
    pass


def migration_files(directory: Path = DEFAULT_DIR) -> list[Path]:
    files = sorted(p for p in directory.glob("*.sql") if p.name[:4].isdigit())
    if not files:
        raise MigrationError(f"no migrations found in {directory}")
    return files


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def migrate(conn: psycopg.Connection, directory: Path = DEFAULT_DIR) -> list[str]:
    """Apply pending migrations. Returns the names applied in this run."""
    conn.autocommit = True
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.schema_migrations (
          version     text PRIMARY KEY,
          checksum    char(64) NOT NULL,
          applied_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    applied = dict(conn.execute("SELECT version, checksum FROM public.schema_migrations").fetchall())
    done: list[str] = []
    for path in migration_files(directory):
        checksum = _checksum(path)
        if path.name in applied:
            if applied[path.name].strip() != checksum:
                raise MigrationError(
                    f"{path.name} changed after it was applied; add a new migration instead"
                )
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute(
                "INSERT INTO public.schema_migrations (version, checksum) VALUES (%s, %s)",
                (path.name, checksum),
            )
        done.append(path.name)
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_ADMIN_DSN"))
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("give --dsn or set PM_ADVISOR_ADMIN_DSN")
    with psycopg.connect(args.dsn) as conn:
        names = migrate(conn, args.dir)
    print("applied: " + (", ".join(names) if names else "nothing, already up to date"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
