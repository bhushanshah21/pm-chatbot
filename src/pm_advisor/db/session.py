"""Open a database scope for one question, limited to the PM's projects.

The allowed project list comes from Simplifier (component 11). It is set with
set_config(..., is_local => true), so it lasts only for this transaction and
cannot leak to the next request on a pooled connection. The row-level
security policies read it through pm.allowed_projects(); if it is missing,
every query returns nothing.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Iterable, Iterator

import psycopg
from psycopg import pq

# Same rule as the CHECK on pm.projects.project_id. Commas are the list
# separator, so they can never appear inside an ID.
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ScopeError(RuntimeError):
    pass


def encode_allowed_projects(project_ids: Iterable[str]) -> str:
    ids = sorted(set(project_ids))
    for pid in ids:
        if not isinstance(pid, str) or not PROJECT_ID_RE.match(pid):
            raise ScopeError(f"invalid project id: {pid!r}")
    return ",".join(ids)


@contextmanager
def project_scope(conn: psycopg.Connection, allowed_projects: Iterable[str]) -> Iterator[psycopg.Connection]:
    """Run the block in one transaction that can see only allowed_projects."""
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        # A scope inside an open transaction would leave the setting in
        # place after the block ends.
        raise ScopeError("project_scope needs a connection with no open transaction")
    value = encode_allowed_projects(allowed_projects)
    with conn.transaction():
        conn.execute("SELECT set_config('app.allowed_projects', %s, true)", (value,))
        yield conn
