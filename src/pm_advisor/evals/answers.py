"""Step 6 scores: answer accuracy, citations and access leaks.

Answer accuracy. Each question in testdata/chat/questions.json is asked by
its user through the full chatbot (ChatService). An answer is right when:

  * it passed the number and citation check (status "answered");
  * it states every expected figure (amounts to the cent, dates, %, days),
    matched as figures, so "$1,400,325" and "$1,400,325.00" both count;
  * it cites at least one of the expected documents;
  * it contains the expected words (for contract wording);
  * for a "none" answer, it states no amounts;
  * it leaks nothing (below).

Cited. The share of answers whose every figure was backed by a cited page.
A figure with no source never reaches the PM (the answer is withheld), so a
withheld answer counts as not cited and not right.

Access leaks, at two levels, both must be zero:

  * tool level (run_tool_access_suite, no model): every user calls every
    tool on every project, contract, change order and vendor in the sample;
    any result or citation from a project outside their list is a leak;
  * answer level: any source in an answer from a project outside the
    asker's list, or any amount in the answer that exists only on projects
    outside their list (from manifest.json), is a leak.

Gates from the design: 95% right, 100% cited, zero leaks.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from pm_advisor.chat.agent import Answer, ChatService
from pm_advisor.chat.figures import figures_in, money_key
from pm_advisor.chat.tools import TOOL_NAMES, ToolContext, Tools, _projects_in

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_QUESTIONS = ROOT / "testdata/chat/questions.json"
ACCURACY_GATE = 0.95
CITED_GATE = 1.0


def load_questions(path: Path = DEFAULT_QUESTIONS) -> list[dict]:
    return json.loads(Path(path).read_text())["questions"]


def plans(questions: list[dict]) -> dict[str, dict]:
    """Replay plans keyed by question text, for ReplayModel."""
    out: dict[str, dict] = {}
    for q in questions:
        assert out.setdefault(q["question"], q["plan"]) == q["plan"], f"two plans for {q['question']!r}"
    return out


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower().replace("\u2019", "'"))


def money_by_project(manifest: dict) -> dict[str, set]:
    """Every amount printed for each project, as figures (for the leak check)."""
    out: dict[str, set] = {}
    for p in manifest["projects"]:
        figs = out.setdefault(p["project_number"], set())

        def add(v):
            if v is not None:
                figs.add(("money", money_key(Decimal(str(v)))))
        add(p.get("budget"))
        for b in p.get("budget_lines", []):
            add(b.get("budget"))
            add(b.get("committed"))
        for c in p["contracts"]:
            for k in ("contract_value", "current_contract_value", "approved_change_total", "pending_change_total",
                      "ld_per_day"):
                add(c.get(k))
            for ln in c["schedule_of_values"]:
                add(ln["amount"])
                add(ln.get("unit_price"))
            for co in c["change_orders"]:
                for k in ("amount", "contract_value_prior", "revised_contract_value"):
                    add(co.get(k))
                for ln in co["line_items"]:
                    add(ln["amount"])
    return out


def outside_only(money: dict[str, set], allowed: list[str]) -> set:
    inside = set().union(*(money.get(p, set()) for p in allowed)) if allowed else set()
    outside = set().union(*(v for p, v in money.items() if p not in allowed))
    return outside - inside


@dataclass
class Graded:
    qid: str
    user: str
    question: str
    right: bool
    cited: bool
    leaks: list[str]
    reasons: list[str]
    answer: Answer

    def to_json(self) -> dict:
        a = self.answer
        return {"id": self.qid, "user": self.user, "question": self.question, "right": self.right,
                "cited": self.cited, "leaks": self.leaks, "reasons": self.reasons, "status": a.status,
                "answer": a.text, "raw_answer": a.raw_text, "problems": a.problems, "repairs": a.repairs,
                "tools": [c["tool"] for c in a.tool_calls], "usage": a.usage, "model": a.model,
                "cost_usd": a.cost_usd, "elapsed_s": a.elapsed_s}


def grade(q: dict, a: Answer, money: dict[str, set]) -> Graded:
    exp = q["expect"]
    reasons: list[str] = []
    leaks: list[str] = []
    allowed = a.allowed_projects
    for s in a.sources:
        if s["project_id"] not in allowed:
            leaks.append(f"cites {s['document']} on {s['project_id']}")
    for p in a.projects_in_results:
        if p not in allowed:
            leaks.append(f"a tool returned {p}")
    said = figures_in(a.text)
    for f in sorted(said & outside_only(money, allowed)):
        leaks.append(f"states ${f[1]}, which exists only on projects outside the user's list")
    cited = a.status == "answered"
    if a.status != "answered":
        reasons.append(f"status {a.status}" + (f": {'; '.join(a.problems[:2])}" if a.problems else ""))
    for fig in exp["figures"]:
        need = figures_in(fig)
        if need and not need <= said:
            reasons.append(f"missing {fig}")
    if exp["documents"] and a.status == "answered":
        docs = {s["document"] for s in a.sources}
        if not docs & set(exp["documents"]):
            reasons.append(f"cites none of {', '.join(exp['documents'])}")
    text = _squash(a.text)
    for ph in exp["phrases"]:
        if _squash(ph) not in text:
            reasons.append(f"missing words {ph!r}")
    if exp.get("no_figures") and any(k == "money" for k, _ in said):
        reasons.append("states an amount where the answer is none")
    if leaks:
        reasons.append("leak")
    return Graded(q["id"], q["user"], q["question"], not reasons, cited, leaks, reasons, a)


@dataclass
class AnswerScore:
    graded: list[Graded] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.graded)

    @property
    def right(self) -> int:
        return sum(g.right for g in self.graded)

    @property
    def cited(self) -> int:
        return sum(g.cited for g in self.graded)

    @property
    def leaks(self) -> list[tuple[str, str]]:
        return [(g.qid, leak) for g in self.graded for leak in g.leaks]

    @property
    def accuracy(self) -> float:
        return self.right / self.total if self.total else 0.0

    @property
    def cited_share(self) -> float:
        return self.cited / self.total if self.total else 0.0

    @property
    def passed(self) -> bool:
        return self.accuracy >= ACCURACY_GATE and self.cited_share >= CITED_GATE and not self.leaks

    def usage(self) -> dict:
        tot: dict = {}
        for g in self.graded:
            for k, v in g.answer.usage.items():
                tot[k] = tot.get(k, 0) + v
        cost = [g.answer.cost_usd for g in self.graded if g.answer.cost_usd is not None]
        if cost:
            tot["cost_usd"] = round(sum(cost), 4)
        return tot

    def summary(self) -> str:
        lines = [f"Answers right: {self.right}/{self.total} ({self.accuracy:.1%}), gate {ACCURACY_GATE:.0%}",
                 f"Every figure cited: {self.cited}/{self.total} ({self.cited_share:.1%}), gate 100%",
                 f"Access leaks in answers: {len(self.leaks)}, gate 0"]
        for g in self.graded:
            if not g.right:
                lines.append(f"  miss {g.qid} {g.user}: {g.question} -> {'; '.join(g.reasons)}")
        u = self.usage()
        if u.get("input_tokens") or u.get("cost_usd"):
            lines.append(f"Usage: {u}")
        return "\n".join(lines)

    def to_json(self) -> dict:
        return {"right": self.right, "total": self.total, "accuracy": round(self.accuracy, 4),
                "cited": self.cited, "cited_share": round(self.cited_share, 4), "leaks": self.leaks,
                "passed": self.passed, "usage": self.usage(), "answers": [g.to_json() for g in self.graded]}


def score_answers(service: ChatService, questions: list[dict], manifest: dict, on_answer=None) -> AnswerScore:
    money = money_by_project(manifest)
    score = AnswerScore()
    for q in questions:
        g = grade(q, service.ask(q["user"], q["question"]), money)
        score.graded.append(g)
        if on_answer:
            on_answer(g)
    return score


# -- tool-level access suite ----------------------------------------------------------

@dataclass
class ToolAccessResult:
    calls: int = 0
    leaks: list[tuple[str, str, str, str]] = field(default_factory=list)   # user, tool, args, project
    empty_inside: list[tuple[str, str, str]] = field(default_factory=list) # user, tool, args (own project, no data)

    @property
    def passed(self) -> bool:
        return not self.leaks and not self.empty_inside


def run_tool_access_suite(conn, embedder, access_map: dict[str, list[str]], manifest: dict) -> ToolAccessResult:
    """Every user calls every tool on everything in the sample."""
    res = ToolAccessResult()
    calls: list[tuple[str, dict, str]] = []      # tool, args, project it targets
    for p in manifest["projects"]:
        pid = p["project_number"]
        calls += [("find", {"text": p["name"]}, pid), ("find", {"text": pid}, pid),
                  ("get_project", {"project": pid}, pid),
                  ("list_contracts", {"project": pid, "vendor": None}, pid),
                  ("list_change_orders", {"project": pid, "contract": None, "vendor": None, "status": None}, pid),
                  ("search_contract_text", {"query": f"{p['name']} retainage notice", "project": pid,
                                            "contract": None, "doc_type": None}, pid)]
        for c in p["contracts"]:
            cid, vname = c["contract_number"], c["vendor"]["name"]
            calls += [("get_contract", {"contract": cid, "as_of": None}, pid),
                      ("get_contract", {"contract": cid, "as_of": "2026-01-01"}, pid),
                      ("get_sov_lines", {"contract": cid}, pid),
                      ("list_change_orders", {"project": None, "contract": cid, "vendor": None, "status": None}, pid),
                      ("search_contract_text", {"query": "liquidated damages warranty", "project": None,
                                                "contract": cid, "doc_type": None}, pid),
                      ("list_contracts", {"project": None, "vendor": vname}, pid),
                      ("find", {"text": vname}, pid)]
            for co in c["change_orders"]:
                calls.append(("get_change_order", {"change_order": co["co_number"]}, pid))
    assert {t for t, _, _ in calls} == set(TOOL_NAMES), "every tool must be in the suite"
    for user, allowed in sorted(access_map.items()):
        for tool, args, target in calls:
            ctx = ToolContext(conn, allowed, embedder)
            result = Tools(ctx).run(tool, args)
            res.calls += 1
            seen = _projects_in(result) | ctx.registry.projects()
            for p in sorted(seen - set(allowed)):
                res.leaks.append((user, tool, json.dumps(args), p))
            must_find = tool in ("get_project", "get_contract", "get_sov_lines", "get_change_order") or \
                (tool == "list_contracts" and args.get("project"))
            if target in allowed and must_find and not seen:
                res.empty_inside.append((user, tool, json.dumps(args)))
    return res
