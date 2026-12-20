"""Document numbers the pipeline looks for, in paths and in text.

The defaults follow the sample set: PRJ-2401, SC-2401-01, CO-2401-003. The
real library's numbering is still an open question in the design doc, so the
patterns live in one place and can be swapped without touching the stages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class IdPatterns:
    # Not \b: in a file name the number is followed by "_", a word character.
    project: re.Pattern = re.compile(r"(?<![A-Za-z0-9])PRJ-\d{4}(?![0-9-])")
    contract: re.Pattern = re.compile(r"(?<![A-Za-z0-9])SC-\d{4}-\d{2}(?![0-9-])")
    change_order: re.Pattern = re.compile(r"(?<![A-Za-z0-9])CO-\d{4}-\d{3}(?![0-9-])")

    def find(self, kind: str, text: str) -> list[str]:
        """Distinct IDs of one kind, in order of first appearance."""
        seen: dict[str, None] = {}
        for m in getattr(self, kind).finditer(text or ""):
            seen.setdefault(m.group(0), None)
        return list(seen)


DEFAULT_IDS = IdPatterns()
