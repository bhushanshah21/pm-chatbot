"""Who may use the review screen.

The design gives the review queue to one role in Simplifier, the PM Controls
Manager. Simplifier's access service is component 11 (build step 7), so for
now the screen asks a RoleSource, and the only real implementation reads a
small CSV (user, role). Step 7 swaps in SimplifierRoleSource without touching
the screen.

The screen calls has_role() on every request, so a role removed in
Simplifier takes effect on the next click.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterable, Protocol

PM_CONTROLS_MANAGER = "PM Controls Manager"


class RoleSource(Protocol):
    def roles(self, user_id: str) -> set[str]: ...


class StaticRoleSource:
    """Roles from a fixed mapping, e.g. a CSV with columns user_id, role."""

    def __init__(self, assignments: Iterable[tuple[str, str]]):
        self._roles: dict[str, set[str]] = {}
        for user, role in assignments:
            self._roles.setdefault(user.strip().lower(), set()).add(role.strip())

    @classmethod
    def from_csv(cls, path: Path) -> "StaticRoleSource":
        with Path(path).open(newline="") as f:
            return cls((row["user_id"], row["role"]) for row in csv.DictReader(f))

    def roles(self, user_id: str) -> set[str]:
        return set(self._roles.get((user_id or "").strip().lower(), set()))


class SimplifierRoleSource:
    """Placeholder for the Simplifier access service (component 11, step 7).

    It will ask Simplifier for the user's roles (with the same 8-hour cache
    rule as project lists) and return them here."""

    def roles(self, user_id: str) -> set[str]:  # pragma: no cover - step 7
        raise NotImplementedError("the Simplifier access service is built in step 7")


def is_reviewer(source: RoleSource, user_id: str | None) -> bool:
    if not user_id:
        return False
    try:
        return PM_CONTROLS_MANAGER in source.roles(user_id)
    except Exception:
        # No answer from the role service means no access, never a guess.
        return False
