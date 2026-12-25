"""Which projects the asking user may see.

Simplifier owns access: pm_advisor.access.AccessService (component 11, build
step 7) asks it. CsvAccessSource reads the sample access list
(pm_access.csv), the stand-in the design names for step 6. Each gives an
AccessList: the projects, when the list was fetched and, when there is no
usable list, why (problem).

The chatbot answers from a list up to MAX_AGE old (the design's 8-hour cap
for when Simplifier is down) and says how old it is when it's not fresh;
past that it doesn't answer at all.
"""

from __future__ import annotations

import csv
import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

MAX_AGE = dt.timedelta(hours=8)
FRESH = dt.timedelta(minutes=15)


@dataclass
class AccessList:
    user_id: str
    projects: list[str]
    fetched_at: dt.datetime
    source: str
    # None, or why there is no list to answer from: "unmapped" (the sign-in
    # maps to no Simplifier user) or "unavailable" (Simplifier is down and no
    # list was ever saved for this user).
    problem: str | None = None

    def age(self, now: dt.datetime) -> dt.timedelta:
        return now - self.fetched_at


class AccessSource(Protocol):
    def allowed(self, user_id: str) -> AccessList: ...


class CsvAccessSource:
    """user_id,name,project_number rows, read once (the sample's pm_access.csv)."""

    def __init__(self, path: Path, clock=None):
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.by_user: dict[str, list[str]] = {}
        self.names: dict[str, str] = {}
        with open(path, newline="") as fh:
            for row in csv.DictReader(fh):
                self.by_user.setdefault(row["user_id"], []).append(row["project_number"])
                self.names[row["user_id"]] = row.get("name") or row["user_id"]

    def allowed(self, user_id: str) -> AccessList:
        return AccessList(user_id, sorted(set(self.by_user.get(user_id, []))), self.clock(), "sample access list")


class StaticAccessSource:
    """A fixed list per user, for tests (fetched_at can be set to test the cap)."""

    def __init__(self, lists: dict[str, list[str]], fetched_at: dt.datetime | None = None):
        self.lists, self.fetched_at = lists, fetched_at

    def allowed(self, user_id: str) -> AccessList:
        when = self.fetched_at or dt.datetime.now(dt.timezone.utc)
        return AccessList(user_id, sorted(self.lists.get(user_id, [])), when, "static")
