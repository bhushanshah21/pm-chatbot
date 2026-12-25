"""Saved project lists (pm.access_snapshots), one row per successful fetch.

The access service writes a row every time Simplifier answers and reads the
newest row when Simplifier doesn't. Rows are keyed by the person's sign-in
(their Entra login, lower-cased), not the pmId, so the saved list still works
when the pmId lookup is the part of Simplifier that is down.

PgSnapshotStore runs as a login in the pm_access role, which alone may read
and write the table (row-level security, migration 0004). The chatbot login
has no grant on it. Rows older than the 8-hour cap are deleted as new ones
arrive, except each user's newest, which the service still needs to say
"your access list is too old".
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Protocol

KEEP = dt.timedelta(hours=8)


@dataclass(frozen=True)
class Snapshot:
    user_id: str
    projects: tuple[str, ...]
    fetched_at: dt.datetime
    source: str = "simplifier"


class SnapshotStore(Protocol):
    def save(self, snap: Snapshot) -> None: ...
    def latest(self, user_id: str) -> Snapshot | None: ...


class MemorySnapshotStore:
    """For tests and the local demo."""

    def __init__(self):
        self.rows: list[Snapshot] = []

    def save(self, snap: Snapshot) -> None:
        self.rows.append(snap)
        cutoff = snap.fetched_at - KEEP
        newest = self.latest(snap.user_id)
        self.rows = [r for r in self.rows if r.user_id != snap.user_id or r.fetched_at >= cutoff or r is newest]

    def latest(self, user_id: str) -> Snapshot | None:
        mine = [r for r in self.rows if r.user_id == user_id]
        return max(mine, key=lambda r: r.fetched_at) if mine else None


class PgSnapshotStore:
    """pm.access_snapshots through a pm_access login. connect() returns a new
    psycopg connection; one is opened per call so a dropped connection never
    takes the service down with it."""

    def __init__(self, connect):
        self.connect = connect

    def save(self, snap: Snapshot) -> None:
        with self.connect() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO pm.access_snapshots (user_id, project_ids, fetched_at, source) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (user_id, fetched_at) DO NOTHING",
                    (snap.user_id, list(snap.projects), snap.fetched_at, snap.source))
                conn.execute(
                    "DELETE FROM pm.access_snapshots WHERE user_id = %s AND fetched_at < %s",
                    (snap.user_id, snap.fetched_at - KEEP))

    def latest(self, user_id: str) -> Snapshot | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT user_id, project_ids, fetched_at, source FROM pm.access_snapshots "
                "WHERE user_id = %s ORDER BY fetched_at DESC LIMIT 1", (user_id,)).fetchone()
        if not row:
            return None
        return Snapshot(row[0], tuple(row[1]), row[2], row[3])
