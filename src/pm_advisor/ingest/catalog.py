"""What the matcher already knows: the project list and what is ingested.

  * projects: the known project numbers and names. In production this is
    Simplifier's project list; for the sample it is manifest-csv/projects.csv.
  * contracts, change orders and project summaries already matched, each
    with the hash of the file that claimed it. A change order can only link
    to a contract in here, and a second file claiming the same number is a
    duplicate or a new version, which a person decides.

Built from a CSV for dry runs, or from the database for incremental runs.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class KnownProject:
    project_id: str
    name: str
    location: str | None = None
    owner: str | None = None


@dataclass
class Catalog:
    projects: dict[str, KnownProject] = field(default_factory=dict)
    contracts: dict[str, tuple[str, str]] = field(default_factory=dict)    # contract_id -> (project_id, sha256)
    change_orders: dict[str, tuple[str, str]] = field(default_factory=dict)  # co_id -> (project_id, sha256)
    summaries: dict[str, str] = field(default_factory=dict)                 # project_id -> sha256

    @classmethod
    def from_projects_csv(cls, path: Path) -> "Catalog":
        """projects.csv with project_number, name and optional location, owner."""
        with Path(path).open(newline="") as f:
            rows = list(csv.DictReader(f))
        return cls(projects={
            r["project_number"]: KnownProject(r["project_number"], r["name"],
                                              r.get("location") or None, r.get("owner") or None)
            for r in rows})

    @classmethod
    def from_db(cls, conn) -> "Catalog":
        """Known projects, plus documents already matched or published."""
        cat = cls()
        for pid, name, location, owner in conn.execute(
                "SELECT project_id, name, location, owner FROM pm.projects"):
            cat.projects[pid] = KnownProject(pid, name, location, owner)
        for sha, doc_type, pid, cid, co_id in conn.execute(
                """SELECT sha256, doc_type, project_id, contract_id, co_id FROM pm.documents
                   WHERE status IN ('matched', 'published')"""):
            cat.claim(doc_type, pid, cid, co_id, sha)
        return cat

    def claim(self, doc_type: str, project_id: str, contract_id: str | None,
              co_id: str | None, sha256: str) -> None:
        if doc_type == "project_summary":
            self.summaries.setdefault(project_id, sha256)
        elif doc_type in ("subcontract", "work_order") and contract_id:
            self.contracts.setdefault(contract_id, (project_id, sha256))
        elif doc_type == "change_order" and co_id:
            self.change_orders.setdefault(co_id, (project_id, sha256))

    def release(self, sha256: str) -> None:
        """Forget what this file claimed, before it is matched again."""
        for table in (self.contracts, self.change_orders):
            for key in [k for k, (_, sha) in table.items() if sha == sha256]:
                del table[key]
        for key in [k for k, sha in self.summaries.items() if sha == sha256]:
            del self.summaries[key]
