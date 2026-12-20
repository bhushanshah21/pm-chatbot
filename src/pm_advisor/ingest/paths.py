"""What a SharePoint-style path says about a file.

    PRJ-2401_Harborview-Medical-Office/02_contracts/SC-2401-01_TerraFirm-Excavation.pdf

gives project PRJ-2401 (folder), contract SC-2401-01 (file name) and the
family "contract" (folder name). The path is relative to the library root.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from pm_advisor.ingest.ids import DEFAULT_IDS, IdPatterns

# Folder or file name words that hint at the document family.
# ID prefixes are matched case-sensitively, so "co-op" is not a change order.
FAMILY_WORDS = (
    (re.compile(r"change[-_ ]?orders?", re.I), "change_order"),
    (re.compile(r"\bCO-\d"), "change_order"),
    (re.compile(r"contracts?|work[-_ ]?orders?", re.I), "contract"),
    (re.compile(r"\bSC-\d"), "contract"),
    (re.compile(r"project[-_ ]?summary|^\d*_?project$", re.I), "project_summary"),
)


@dataclass
class PathEvidence:
    rel_path: str
    project_ids: list[str]
    contract_ids: list[str]
    co_ids: list[str]
    family: str | None
    family_conflict: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"rel_path": self.rel_path, "project_ids": self.project_ids,
                "contract_ids": self.contract_ids, "co_ids": self.co_ids,
                "family": self.family, "family_conflict": self.family_conflict}


def _family(part: str) -> str | None:
    for pattern, fam in FAMILY_WORDS:
        if pattern.search(part):
            return fam
    return None


def path_evidence(rel_path: str, ids: IdPatterns = DEFAULT_IDS) -> PathEvidence:
    p = PurePosixPath(rel_path)
    parts = list(p.parts)
    joined = "/".join(parts)
    # The nearest folder's hint, then the file name's. They must agree.
    folder_fam = next((f for f in (_family(x) for x in reversed(parts[:-1])) if f), None)
    file_fam = _family(p.stem)
    fams = [f for f in (folder_fam, file_fam) if f]
    conflict = sorted(set(fams)) if len(set(fams)) > 1 else []
    return PathEvidence(
        rel_path=rel_path,
        project_ids=ids.find("project", joined),
        contract_ids=ids.find("contract", joined),
        co_ids=ids.find("change_order", joined),
        family=fams[0] if fams and not conflict else None,
        family_conflict=conflict,
    )
