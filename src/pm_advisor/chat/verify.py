"""The number and citation check every answer passes before a PM sees it.

An answer may state a figure (money, percentage, date, day count) only if a
source cited in the same sentence prints that figure, or the figure was
computed from that source by a tool. Sources are the [S#] ids the tools
handed out in this conversation (sources.py). Figures the PM typed in the
question (such as the date in "on April 1, 2025") and today's date are
exempt.

A failed check sends the answer back to the model once with the problems;
if it fails again, the PM gets no figures at all, only a note that the
answer couldn't be checked (agent.py). So a number with no document behind
it never reaches a PM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pm_advisor.chat.figures import Figure, figures_in
from pm_advisor.chat.sources import SourceRegistry

CITE_RE = re.compile(r"\[(S\d+(?:\s*[,;]\s*S\d+)*)\]")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\-*\d])")


@dataclass
class Check:
    ok: bool
    figures: int = 0                    # figures checked
    problems: list[str] = field(default_factory=list)
    cited: list[str] = field(default_factory=list)     # source ids in order of first use

    def feedback(self) -> str:
        return ("Your answer did not pass the citation check:\n- " + "\n- ".join(self.problems) +
                "\nRewrite the answer. Write every figure exactly as a tool returned it, followed by the [S#] "
                "of a source that backs it. Leave out any figure no tool result backs, and do not compute new "
                "figures yourself.")


def cites_in(text: str) -> list[str]:
    out = []
    for m in CITE_RE.finditer(text or ""):
        for sid in re.split(r"\s*[,;]\s*", m.group(1)):
            if sid not in out:
                out.append(sid)
    return out


def _units(text: str) -> list[str]:
    units = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            units.extend(p for p in _SENTENCE_END.split(line) if p.strip())
    return units


def check_answer(text: str, registry: SourceRegistry, exempt: set[Figure] = frozenset()) -> Check:
    problems: list[str] = []
    count = 0
    cited = cites_in(text)
    for sid in cited:
        if sid not in registry.by_id:
            problems.append(f"[{sid}] is not a source from this conversation")
    lines = (text or "").splitlines()
    for unit in _units(text):
        figs = figures_in(CITE_RE.sub(" ", unit)) - set(exempt)
        if not figs:
            continue
        count += len(figs)
        ids = [s for s in cites_in(unit) if s in registry.by_id]
        if not ids:
            # A figure in a list line or table row can share its line's citation.
            line = next((ln for ln in lines if unit in ln), "")
            ids = [s for s in cites_in(line) if s in registry.by_id]
        if not ids:
            problems.append(f"no citation for {', '.join(_show(f) for f in sorted(figs))} in: {unit.strip()[:120]}")
            continue
        backed = set().union(*(registry.by_id[s].figures for s in ids))
        for f in sorted(figs - backed):
            problems.append(f"{_show(f)} is not in the cited source{'s' if len(ids) > 1 else ''} "
                            f"{', '.join(ids)}: {unit.strip()[:120]}")
    return Check(not problems, count, problems, [s for s in cited if s in registry.by_id])


def _show(f: Figure) -> str:
    kind, value = f
    return {"money": f"${value}", "percent": f"{value}%", "days": f"{value} days"}.get(kind, value)


def render(text: str, cited: list[str]) -> str:
    """[S5] -> [1] in order of first use, so the PM sees short footnotes."""
    number = {sid: i for i, sid in enumerate(cited, start=1)}

    def sub(m):
        ids = [s for s in re.split(r"\s*[,;]\s*", m.group(1)) if s in number]
        return "[" + ", ".join(str(number[s]) for s in ids) + "]" if ids else ""
    return CITE_RE.sub(sub, text).strip()
