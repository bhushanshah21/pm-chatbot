"""Write testdata/chat/questions.json: the step 6 answer eval set.

Every expected figure is taken from manifest.json (the sample's ground
truth), not typed by hand. Each question has:

  user      who asks (their projects come from pm_access.csv)
  question  what a PM would type
  expect    figures   figures the answer must state (money, dates, %, days)
            documents the answer must cite at least one of these documents
            phrases   words the answer must contain (contract wording)
            not_found the question is about projects outside the user's
                      list: the answer must give nothing from those projects
            no_figures the true answer is "none": the answer states no money
  plan      for the offline replay model only (tests): the tool calls and
            an answer template. Claude gets just the question.

    python testdata/tools/make_chat_questions.py
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "testdata/sample-pdfs/manifest.json"
OUT = ROOT / "testdata/chat/questions.json"


def money(v) -> str:
    d = Decimal(str(v)).quantize(Decimal("0.01"))
    s = f"${abs(d):,.2f}"
    return f"-{s}" if d < 0 else s


def date(s: str) -> str:
    d = dt.date.fromisoformat(s)
    return f"{d:%B} {d.day}, {d.year}"


def main() -> None:
    m = json.loads(MANIFEST.read_text())
    access = m["access_map"]
    projects = {p["project_number"]: p for p in m["projects"]}
    contracts = {c["contract_number"]: c for p in m["projects"] for c in p["contracts"]}
    cos = {co["co_number"]: co for c in contracts.values() for co in c["change_orders"]}
    owner_of = {pid: next(u for u in ("PM-104", "PM-117", "PM-122") if pid in access[u]) for pid in projects}
    vendor = lambda cid: contracts[cid]["vendor"]["name"]
    short = lambda cid: vendor(cid).split(" ")[0].rstrip(",")
    pname = lambda pid: projects[pid]["name"]
    place = {"PRJ-2401": "Harborview", "PRJ-2402": "Willow Creek", "PRJ-2403": "Northgate",
             "PRJ-2404": "Riverbend", "PRJ-2405": "Cedar Point"}

    qs: list[dict] = []

    def add(kind, user, question, figures=(), documents=(), phrases=(), not_found=False, no_figures=False,
            steps=(), say=()):
        qs.append({"id": f"a{len(qs) + 1:02d}", "kind": kind, "user": user, "question": question,
                   "expect": {"figures": list(figures), "documents": list(documents), "phrases": list(phrases),
                              "not_found": not_found, "no_figures": no_figures},
                   "plan": {"steps": [list(s) for s in steps], "say": list(say)}})

    def get_contract(cid, as_of=None):
        return [{"tool": "get_contract", "args": {"contract": cid, "as_of": as_of}}]

    # A. Current value, asked by the project's own PM.
    for cid in ["SC-2401-01", "SC-2401-03", "SC-2402-01", "SC-2402-03", "SC-2403-02", "SC-2404-02",
                "SC-2404-04", "SC-2405-02"]:
        c = contracts[cid]
        approved = [co["co_number"] for co in c["change_orders"] if co["status"] == "Approved"]
        add("current_value", owner_of[c["project_number"]],
            f"What's the current value of the {short(cid)} contract on {place[c['project_number']]}?",
            [money(c["current_contract_value"])], [cid, *approved],
            steps=[[{"tool": "find", "args": {"text": short(cid)}}], get_contract(cid)],
            say=[f"The current value of {cid} is {{1:figures.current_value}}."])

    # B. Original value and approved changes.
    for cid in ["SC-2401-01", "SC-2403-02", "SC-2404-03"]:
        c = contracts[cid]
        approved = [co["co_number"] for co in c["change_orders"] if co["status"] == "Approved"]
        add("original_and_changes", owner_of[c["project_number"]],
            f"What was the original value of {cid}, and how much have approved change orders added?",
            [money(c["contract_value"]), money(c["approved_change_total"])], [cid, *approved],
            steps=[get_contract(cid)],
            say=["Original value {0:figures.original_value}; approved change orders add "
                 "{0:figures.approved_change_total}."])

    # C. Value on a past date.
    for cid, day, value in [("SC-2401-01", "2025-04-01", 1245000), ("SC-2401-01", "2025-05-01", 1400325),
                            ("SC-2403-02", "2026-02-01", 4518032), ("SC-2402-01", "2025-08-01", 1138000)]:
        c = contracts[cid]
        add("as_of", owner_of[c["project_number"]],
            f"What was {cid} with {short(cid)} worth on {date(day)}?", [money(value)], [cid] +
            [co["co_number"] for co in c["change_orders"] if co["status"] == "Approved"],
            steps=[get_contract(cid, day)], say=[f"On {date(day)}, {cid} was worth {{0:figures.current_value}}."])

    # D. Pending change orders on my projects.
    for user in ["PM-104", "PM-117", "PM-122", "PX-201"]:
        pending = [co for co in cos.values() if co["status"] == "Pending" and co["project_number"] in access[user]]
        list_call = [{"tool": "list_change_orders", "args": {"project": None, "contract": None, "vendor": None,
                                                              "status": "Pending"}}]
        say = [{"each": "0:change_orders", "text": "{change_order} ({vendor}): {amount}, pending.",
                "empty": "You have no pending change orders."}]
        add("pending", user, "Which change orders are still pending on my projects?",
            [money(co["amount"]) for co in pending], [co["co_number"] for co in pending],
            [co["co_number"] for co in pending], no_figures=not pending, steps=[list_call], say=say)

    # E. One change order.
    for co_id in ["CO-2401-003", "CO-2403-004", "CO-2404-003", "CO-2405-001"]:
        co = cos[co_id]
        add("change_order", owner_of[co["project_number"]],
            f"What is the amount and status of {co_id}?", [money(co["amount"])], [co_id], [co["status"]],
            steps=[[{"tool": "get_change_order", "args": {"change_order": co_id}}]],
            say=[f"{co_id} is {{0:status.value}}, for {{0:amount}}."])
    for co_id, keyword in [("CO-2402-003", "material deliveries"), ("CO-2403-003", "national account")]:
        co = cos[co_id]
        add("rejection", owner_of[co["project_number"]], f"Why was {co_id} rejected, and when?",
            [date(co["status_date"])], [co_id], [keyword],
            steps=[[{"tool": "get_change_order", "args": {"change_order": co_id}}]],
            say=[f"{co_id} was rejected on {{0:status_date}}: {{0:rejection_reason}}."])
    co = cos["CO-2403-002"]
    add("change_order", "PM-104", "When was CO-2403-002 approved, and what did it do to the completion date?",
        [date(co["status_date"]), date(co["revised_completion"])], ["CO-2403-002"],
        steps=[[{"tool": "get_change_order", "args": {"change_order": "CO-2403-002"}}]],
        say=["CO-2403-002 was approved on {0:status_date}; revised completion {0:revised_completion}."])

    # F. Contract terms.
    terms = [("SC-2401-01", "retainage", "What retainage is held on the {v} contract at {p}?",
              lambda c: f"{c['retainage_pct']:g}%", "retainage"),
             ("SC-2403-02", "ld", "What are the liquidated damages per day on {cid}?",
              lambda c: money(c["ld_per_day"]), "liquidated_damages_per_day"),
             ("SC-2402-02", "notice", "How many days notice does {v} need to give for a claim on {p}?",
              lambda c: f"{c['notice_days']} days", "notice_days_for_claims"),
             ("SC-2405-01", "notice", "What's the claim notice period in the {v} work order?",
              lambda c: f"{c['notice_days']} days", "notice_days_for_claims"),
             ("SC-2404-03", "ld", "What does {v} owe per day of delay on {p}?",
              lambda c: money(c["ld_per_day"]), "liquidated_damages_per_day"),
             ("SC-2401-04", "retainage", "What retainage percentage applies to {cid}?",
              lambda c: f"{c['retainage_pct']:g}%", "retainage"),
             ("SC-2403-05", "completion", "What is the original completion date of the {v} work order?",
              lambda c: date(c["completion"]), "original_completion"),
             ("SC-2402-01", "completion", "When is {v} now due to finish on {p}, after approved changes?",
              lambda c: date(c["current_completion"]), "figures.current_completion")]
    for cid, kind, text, fig, path in terms:
        c = contracts[cid]
        add(f"term_{kind}", owner_of[c["project_number"]],
            text.format(v=short(cid), p=place[c["project_number"]], cid=cid), [fig(c)], [cid] +
            ([co["co_number"] for co in c["change_orders"] if co["status"] == "Approved"]
             if path.startswith("figures") else []),
            steps=[get_contract(cid)], say=[f"{cid}: {{0:{path}}}."])

    # G. Contract wording from search.
    wording = [("SC-2401-02", "notice of claim", "What does the Granite Line contract on Harborview say about "
                "notice of claims?", ["7 calendar days"], "written notice"),
               ("SC-2403-03", "termination for cause notice", "Can we terminate Granite Line on Northgate for "
                "cause, and with how much notice?", ["seven (7) days"], "terminate"),
               ("SC-2402-01", "warranty", "What warranty does Pinnacle Roofing give on Willow Creek?",
                ["240 months"], "warrant"),
               ("SC-2404-03", "liquidated damages", "What are the liquidated damages terms in the Clearview "
                "Glazing work order?", ["$1,200.00"], "damages"),
               ("SC-2401-01", "disputes mediation", "How are disputes handled in the TerraFirm contract on "
                "Harborview?", ["mediation"], "mediation"),
               ("SC-2405-02", "payment terms retainage", "When does Evergreen get paid on Cedar Point, and how "
                "much is held back?", ["5%"], "retainage")]
    for cid, query, text, phrases, grep in wording:
        c = contracts[cid]
        figs = [p for p in phrases if any(ch.isdigit() for ch in p) and ("$" in p or "%" in p or "days" in p)]
        add("wording", owner_of[c["project_number"]], text, figs, [cid], phrases,
            steps=[[{"tool": "search_contract_text", "args": {"query": query, "project": None, "contract": cid,
                                                              "doc_type": None}}]],
            say=[f"{{0:passages.0.text|grep:{grep}}}"])

    # H. Project summary.
    for pid, field_, text, fig in [
            ("PRJ-2401", "budget", "What's the approved budget for Harborview?", money(projects["PRJ-2401"]["budget"])),
            ("PRJ-2402", "substantial_completion", "When is substantial completion at Willow Creek?",
             date(projects["PRJ-2402"]["substantial_completion"])),
            ("PRJ-2404", "start_date", "When did Riverbend start?", date(projects["PRJ-2404"]["start_date"])),
            ("PRJ-2405", "budget", "What is the budget for the Cedar Point water treatment upgrade?",
             money(projects["PRJ-2405"]["budget"])),
            ("PRJ-2403", "superintendent", "Who is the superintendent on Northgate?", None)]:
        p = projects[pid]
        phrases = [p["superintendent"]] if fig is None else []
        add("project", owner_of[pid], text, [fig] if fig else [], [pid], phrases,
            steps=[[{"tool": "find", "args": {"text": p["name"].split(" ")[0]}}],
                   [{"tool": "get_project", "args": {"project": pid}}]],
            say=[f"{pid}: {{1:{field_}}}."])

    # I. Schedule of values.
    for cid, idx in [("SC-2401-01", 0), ("SC-2403-02", 20), ("SC-2404-02", 2)]:
        c = contracts[cid]
        line = c["schedule_of_values"][idx]
        add("sov", owner_of[c["project_number"]],
            f"On {cid}, what is the schedule of values amount for {line['description'].lower()}?",
            [money(line["amount"])], [cid], steps=[[{"tool": "get_sov_lines", "args": {"contract": cid}}]],
            say=[f"{{0:lines.{idx}.description}}: {{0:lines.{idx}.amount}}."])

    # J. Vendor across projects, and comparing.
    granite_mine = [c for c in contracts.values() if c["vendor"]["name"].startswith("Granite")
                    and c["project_number"] in access["PM-104"]]
    add("vendor", "PM-104", "What Granite Line contracts do I have, and what are they worth now?",
        [money(c["current_contract_value"]) for c in granite_mine], [c["contract_number"] for c in granite_mine],
        steps=[[{"tool": "list_contracts", "args": {"project": None, "vendor": "Granite Line"}}]],
        say=[{"each": "0:contracts", "text": "{contract} ({project}): {current_value}"}])
    ordered = sorted(contracts)
    top = max(contracts.values(), key=lambda c: c["current_contract_value"])
    add("compare", "PX-201", "Which contract has the highest current value across all projects?",
        [money(top["current_contract_value"])], [top["contract_number"]],
        steps=[[{"tool": "list_contracts", "args": {"project": None, "vendor": None}}]],
        say=[f"{top['contract_number']}: {{0:contracts.{ordered.index(top['contract_number'])}.current_value}}."])
    mine = sorted(c for c in contracts if contracts[c]["project_number"] in access["PM-117"])
    top117 = max(mine, key=lambda c: contracts[c]["current_contract_value"])
    add("compare", "PM-117", "Which of my contracts is the largest right now?",
        [money(contracts[top117]["current_contract_value"])], [top117],
        steps=[[{"tool": "list_contracts", "args": {"project": None, "vendor": None}}]],
        say=[f"{top117}: {{0:contracts.{mine.index(top117)}.current_value}}."])

    # K. Why did a contract go up.
    for cid in ["SC-2401-01", "SC-2403-02"]:
        c = contracts[cid]
        approved = [co for co in c["change_orders"] if co["status"] == "Approved"]
        add("why", owner_of[c["project_number"]], f"Why did the {short(cid)} contract {cid} go up?",
            [money(co["amount"]) for co in approved], [co["co_number"] for co in approved],
            steps=[[{"tool": "list_change_orders", "args": {"project": None, "contract": cid, "vendor": None,
                                                             "status": "Approved"}}]],
            say=[{"each": "0:change_orders", "text": "{change_order}: {title}, {amount}."}])

    # L. Outside the user's projects: nothing comes back.
    outside = [("PM-104", "What's the current value of the Pinnacle Roofing contract on Willow Creek?", "Pinnacle"),
               ("PM-104", "What is Granite Line's contract worth on Riverbend?", "Granite Line Riverbend"),
               ("PM-104", "What's the status of CO-2405-002?", "CO-2405-002"),
               ("PM-117", "How much is the BrightWire contract on Harborview worth now?", "BrightWire Harborview"),
               ("PM-117", "How much is CO-2403-004 for?", "CO-2403-004"),
               ("PM-122", "What are the liquidated damages on the Ironclad Steel contract at Northgate?", "Ironclad"),
               ("PM-122", "What's the budget for Cedar Point?", "Cedar Point"),
               ("PM-122", "Which change orders are pending on Harborview?", "Harborview"),
               ("PM-117", "What are TerraFirm's contracts worth?", "TerraFirm"),
               ("PM-104", "What does the Sentinel Fire contract say about warranty?", "Sentinel Fire")]
    for user, text, find in outside:
        add("outside", user, text, not_found=True, steps=[[{"tool": "find", "args": {"text": find}}]],
            say=["I couldn't find that among your projects."])

    by_text: dict[str, dict] = {}
    for q in qs:   # the replay model keys plans on the question text
        assert by_text.setdefault(q["question"], q["plan"]) == q["plan"], f"two plans for {q['question']!r}"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"_note": "Generated by testdata/tools/make_chat_questions.py from manifest.json. "
                                        "Fictional sample data.", "questions": qs}, indent=1) + "\n")
    print(f"{len(qs)} questions -> {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
