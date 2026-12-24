"""Access-leak suite: every user asks about every project.

For each user in the access map and each project in the database, this reads
every project-scoped api view, and the as-of contract function, inside a
project_scope built from that user's list, filtered to the one project. A row
for a project outside the list is a leak. An allowed project with no project
row is reported as missing, because a filter that blocks everything would
also show zero leaks.

The access gate is zero leaks; it blocks release.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from pm_advisor.db.session import project_scope

# Every api relation that carries project_id. tests/test_access_rls.py checks
# that this list covers every such view, so a new view can't be missed.
PROJECT_SCOPED_VIEWS = (
    "projects", "project_milestones", "budget_lines", "contracts", "sov_lines",
    "change_orders", "co_line_items", "co_status_events", "documents", "chunks",
    "field_provenance", "contract_summary", "project_freshness",
)


@dataclass
class AccessResult:
    checks: int = 0
    leaks: list[tuple[str, str, str, int]] = field(default_factory=list)      # user, project, source, rows
    missing: list[tuple[str, str]] = field(default_factory=list)              # user, allowed project with no row
    vendor_leaks: list[tuple[str, str]] = field(default_factory=list)         # user, vendor seen without a visible contract

    @property
    def passed(self) -> bool:
        return not self.leaks and not self.missing and not self.vendor_leaks


def _count(conn: psycopg.Connection, relation: sql.Composable, project_id: str) -> int:
    query = sql.SQL("SELECT count(*) FROM {} WHERE project_id = %s").format(relation)
    return conn.execute(query, (project_id,)).fetchone()[0]


def run_access_suite(
    chatbot_conn: psycopg.Connection,
    access_map: dict[str, list[str]],
    all_projects: list[str],
    as_of_dates: tuple[str, ...] = ("2025-04-01", "2026-12-20"),
) -> AccessResult:
    result = AccessResult()
    for user, allowed in sorted(access_map.items()):
        allowed_set = set(allowed)
        with project_scope(chatbot_conn, allowed):
            for project in all_projects:
                sources: list[tuple[str, sql.Composable]] = [
                    (f"api.{v}", sql.Identifier("api", v)) for v in PROJECT_SCOPED_VIEWS
                ]
                sources += [
                    (f"api.contract_summary_as_of({d})",
                     sql.SQL("api.contract_summary_as_of({})").format(sql.Literal(d)))
                    for d in as_of_dates
                ]
                for name, relation in sources:
                    rows = _count(chatbot_conn, relation, project)
                    result.checks += 1
                    if project not in allowed_set and rows:
                        result.leaks.append((user, project, name, rows))
                if project in allowed_set and _count(chatbot_conn, sql.Identifier("api", "projects"), project) == 0:
                    result.missing.append((user, project))

            # Vendors are shared: every vendor a user can see must have a
            # contract on one of the user's projects.
            rows = chatbot_conn.execute(
                """
                SELECT v.vendor_id
                FROM api.vendors v
                WHERE NOT EXISTS (SELECT 1 FROM api.contracts c
                                  WHERE c.vendor_id = v.vendor_id AND c.project_id = ANY (%s))
                """,
                (sorted(allowed_set),),
            ).fetchall()
            result.checks += 1
            result.vendor_leaks += [(user, r[0]) for r in rows]
    return result
