"""The chatbot's fixed tools: eight read-only, parameterized lookups.

Every call runs in its own project_scope transaction, as the chatbot login,
on the api views only, so row-level security decides what exists for the
asking PM. The model never writes SQL or a project filter and can't widen
one: a project, contract or vendor outside the PM's list looks exactly like
one that doesn't exist ("not found among your projects").

Every figure comes back as {"value": ..., "cite": ["S1", ...]}: the sources
(document and page) it is printed on, from api.field_provenance, or for a
computed figure such as a contract's current value, the documents it is
computed from. Contract wording comes from the step 5 hybrid search with the
pages of each passage. The SourceRegistry keeps the ids for the whole
conversation, so the same page is always the same S number.

    find                  names, numbers and addresses to IDs (do this first)
    get_project           a project's summary figures and its contracts
    list_contracts        contracts with original, approved, pending, current value
    get_contract          one contract's terms and figures, optionally as of a date
    list_change_orders    change orders by project, contract, vendor or status
    get_change_order      one change order with its line items
    get_sov_lines         a contract's schedule of values
    search_contract_text  contract and change order wording (hybrid search)
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal

from psycopg.rows import dict_row

from pm_advisor.chat.figures import format_date, format_money
from pm_advisor.chat.sources import DocInfo, Source, SourceRegistry
from pm_advisor.db.session import project_scope
from pm_advisor.search.embed import Embedder
from pm_advisor.search.query import freshness, search

PROJECT_RE = re.compile(r"\bPRJ-\d{4}\b", re.I)
CONTRACT_RE = re.compile(r"\bSC-\d{4}-\d{2}\b", re.I)
CO_RE = re.compile(r"\bCO-\d{4}-\d{3}\b", re.I)
STATUSES = ("Approved", "Pending", "Rejected")
# Not-found results never repeat the ID or name asked for, so a result can't
# carry another project's number back (and the leak check stays exact).
NOT_FOUND = "not found among your projects"
SEARCH_TEXT_CHARS = 1800

_STOP = frozenset("""a an and the of on at in for to by with from is are was what which who how my our
contract contracts project projects co change order orders company inc llc co. corp vendor sub
subcontract subcontractor building""".split())


class ToolError(Exception):
    """A bad argument. Goes back to the model as an error result."""


@dataclass
class ToolContext:
    conn: object                         # psycopg connection of the chatbot login, autocommit
    allowed_projects: list[str]
    embedder: Embedder
    registry: SourceRegistry = field(default_factory=SourceRegistry)
    today: dt.date = field(default_factory=dt.date.today)
    calls: list[dict] = field(default_factory=list)   # every call, for logs and the eval

    def query(self, sql: str, params=()) -> list[dict]:
        with project_scope(self.conn, self.allowed_projects) as scoped:
            with scoped.cursor(row_factory=dict_row) as cur:
                return cur.execute(sql, params).fetchall()


# -- tool definitions (sent to the model) -------------------------------------------

def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_OPT_STR = {"type": ["string", "null"]}
_AS_OF = {"type": ["string", "null"],
          "description": "A date as YYYY-MM-DD to get figures as they stood at the end of that day; "
                         "null for today."}

TOOL_DEFINITIONS = [
    {"name": "find",
     "description": "Turn a name, number or address into IDs: projects (PRJ-...), vendors and their "
                    "contracts (SC-...), change orders (CO-...). Use it first whenever the question names "
                    "something instead of giving its ID. Only the user's own projects can be found.",
     "input_schema": _obj({"text": {"type": "string", "description": "What the user called it, e.g. "
                                    "'BrightWire', 'the medical office', 'Tacoma', 'SC-2401-03'."}}, ["text"])},
    {"name": "get_project",
     "description": "A project's summary: owner, location, PM, budget, start and substantial completion "
                    "dates, delivery method, and each of its contracts with the current value.",
     "input_schema": _obj({"project": {"type": "string", "description": "Project ID, e.g. PRJ-2401."}},
                          ["project"])},
    {"name": "list_contracts",
     "description": "Contracts with original value, approved and pending change totals, current value and "
                    "current completion date. Filter by project and/or vendor; with neither, lists every "
                    "contract the user can see (use it to compare across projects).",
     "input_schema": _obj({"project": _OPT_STR, "vendor": _OPT_STR}, ["project", "vendor"])},
    {"name": "get_contract",
     "description": "One contract's terms (scope, executed, start and completion dates, payment terms, "
                    "retainage, liquidated damages per day, notice days for claims, warranty) and its "
                    "figures (original value, approved and pending change totals, current value), with "
                    "its change orders. With as_of, figures are as they stood at the end of that date.",
     "input_schema": _obj({"contract": {"type": "string", "description": "Contract ID, e.g. SC-2401-01."},
                           "as_of": _AS_OF}, ["contract", "as_of"])},
    {"name": "list_change_orders",
     "description": "Change orders filtered by project, contract, vendor and/or status (Approved, Pending, "
                    "Rejected), with totals per status. All filters optional.",
     "input_schema": _obj({"project": _OPT_STR, "contract": _OPT_STR, "vendor": _OPT_STR,
                           "status": {"anyOf": [{"type": "string", "enum": list(STATUSES)}, {"type": "null"}]}},
                          ["project", "contract", "vendor", "status"])},
    {"name": "get_change_order",
     "description": "One change order: reason, title, description, amount, schedule days, status and "
                    "decision date, who decided, rejection reason, contract value before and after, "
                    "revised completion, and its line items.",
     "input_schema": _obj({"change_order": {"type": "string", "description": "Change order ID, e.g. "
                                            "CO-2401-003."}}, ["change_order"])},
    {"name": "get_sov_lines",
     "description": "A contract's schedule of values: each line's item, description, quantity, unit, unit "
                    "price and amount, and the total.",
     "input_schema": _obj({"contract": {"type": "string"}}, ["contract"])},
    {"name": "search_contract_text",
     "description": "Search the wording of contracts, work orders, change orders and project summaries "
                    "(clauses such as notice of claim, liquidated damages, warranty, insurance, termination, "
                    "change order descriptions). Returns passages with their document and pages. Narrow by "
                    "project and/or contract when the question names one.",
     "input_schema": _obj({"query": {"type": "string"}, "project": _OPT_STR, "contract": _OPT_STR,
                           "doc_type": {"anyOf": [{"type": "string", "enum": ["subcontract", "work_order",
                                                                              "change_order", "project_summary"]},
                                                  {"type": "null"}]}},
                          ["query", "project", "contract", "doc_type"])},
]
for _t in TOOL_DEFINITIONS:
    _t["strict"] = True
TOOL_NAMES = [t["name"] for t in TOOL_DEFINITIONS]


# -- helpers ---------------------------------------------------------------------

def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3 and w not in _STOP]


def _match(text: str, hay: str) -> int:
    hay_words = set(re.findall(r"[a-z0-9]+", (hay or "").lower()))
    return sum(1 for w in _words(text) if w in hay_words or any(h.startswith(w) for h in hay_words if len(w) >= 5))


def _id(pattern: re.Pattern, value: str | None) -> str | None:
    m = pattern.search(value or "")
    return m.group(0).upper() if m else None


class Tools:
    def __init__(self, ctx: ToolContext):
        self.ctx = ctx
        self._docs: dict[str, DocInfo] | None = None

    # -- running a call ---------------------------------------------------------

    def run(self, name: str, args: dict) -> dict:
        if name not in TOOL_NAMES:
            raise ToolError(f"unknown tool {name}")
        before = len(self.ctx.registry)
        try:
            result = getattr(self, name)(**(args or {}))
        except TypeError as exc:
            raise ToolError(f"bad arguments: {exc}") from exc
        self.ctx.calls.append({"tool": name, "args": args, "new_sources": len(self.ctx.registry) - before,
                               "projects": sorted(_projects_in(result))})
        return result

    # -- shared lookups -----------------------------------------------------------

    def docs(self) -> dict[str, DocInfo]:
        if self._docs is None:
            rows = self.ctx.query("SELECT document_id::text AS id, project_id, contract_id, co_id, source_uri "
                                  "FROM api.documents")
            self._docs = {r["id"]: DocInfo(r["id"], r["co_id"] or r["contract_id"] or r["project_id"],
                                           r["source_uri"], r["project_id"]) for r in rows}
        return self._docs

    def _prov(self, table: str, keys: list[str]) -> dict[tuple[str, str], dict]:
        if not keys:
            return {}
        rows = self.ctx.query(
            "SELECT row_key, column_name, document_id::text AS document_id, page, quoted_span "
            "FROM api.field_provenance WHERE table_name = %s AND row_key = ANY(%s)", (table, keys))
        return {(r["row_key"], r["column_name"]): r for r in rows}

    def _cite(self, prov: dict, key: str, column: str, value, fallback_doc: str | None = None) -> list[Source]:
        p = prov.get((key, column))
        docs = self.docs()
        if p and p["document_id"] in docs:
            return [self.ctx.registry.add(docs[p["document_id"]], p["page"], quote=p["quoted_span"], value=value)]
        if fallback_doc and fallback_doc in docs:
            return [self.ctx.registry.add(docs[fallback_doc], 1, value=value)]
        return []

    def _fig(self, value, sources: list[Source], kind: str = "money") -> dict | None:
        if value is None:
            return None
        if kind == "money":
            shown = format_money(value)
        elif kind == "date":
            shown = format_date(value)
        elif kind == "percent":
            shown = f"{Decimal(str(value)).normalize():f}%"
        elif kind == "days":
            shown = f"{value} days"
        else:
            shown = value
        self.ctx.registry.back(sources, value)
        return {"value": shown, "cite": sorted({s.sid for s in sources}, key=lambda x: int(x[1:]))}

    def _project_id(self, value: str | None, required: bool = True) -> str | None:
        if not value:
            if required:
                raise ToolError("project is required")
            return None
        pid = _id(PROJECT_RE, value)
        if pid:
            return pid
        rows = self.ctx.query("SELECT project_id, name, location, owner FROM api.projects")
        best = _best(value, rows, lambda r: f"{r['name']} {r['location']} {r['owner']}")
        return best["project_id"] if best else "PRJ-0000"

    def _vendor_ids(self, value: str | None) -> list[str] | None:
        if not value:
            return None
        rows = self.ctx.query("SELECT vendor_id, canonical_name, aliases FROM api.vendors")
        scored = [(_match(value, f"{r['canonical_name']} {' '.join(r['aliases'] or [])}"), r) for r in rows]
        top = max((s for s, _ in scored), default=0)
        return [r["vendor_id"] for s, r in scored if s and s == top] or ["-none-"]

    # -- the tools ----------------------------------------------------------------

    def find(self, text: str) -> dict:
        out: dict = {"projects": [], "vendors": [], "contracts": [], "change_orders": []}
        projects = self.ctx.query("SELECT project_id, name, location, owner FROM api.projects ORDER BY project_id")
        contracts = self.ctx.query("SELECT contract_id, project_id, vendor_id, vendor_name, scope FROM api.contracts "
                                   "ORDER BY contract_id")
        vendors = self.ctx.query("SELECT vendor_id, canonical_name, aliases FROM api.vendors ORDER BY vendor_id")
        cos = self.ctx.query("SELECT co_id, project_id, contract_id, title FROM api.change_orders ORDER BY co_id")
        ids = {m.upper() for m in re.findall(r"\b(?:PRJ-\d{4}|SC-\d{4}-\d{2}|CO-\d{4}-\d{3})\b", text, re.I)}
        for p in projects:
            if p["project_id"] in ids or _match(text, f"{p['name']} {p['location']} {p['owner']}"):
                out["projects"].append({"project": p["project_id"], "name": p["name"], "location": p["location"],
                                        "owner": p["owner"]})
        for v in vendors:
            if _match(text, f"{v['canonical_name']} {' '.join(v['aliases'] or [])}"):
                out["vendors"].append({"vendor": v["canonical_name"], "contracts": [
                    {"contract": c["contract_id"], "project": c["project_id"], "scope": c["scope"]}
                    for c in contracts if c["vendor_id"] == v["vendor_id"]]})
        for c in contracts:
            if c["contract_id"] in ids or c["project_id"] in ids or _match(text, c["scope"] or ""):
                out["contracts"].append({"contract": c["contract_id"], "project": c["project_id"],
                                         "vendor": c["vendor_name"], "scope": c["scope"]})
        for co in cos:
            if co["co_id"] in ids or co["contract_id"] in ids:
                out["change_orders"].append({"change_order": co["co_id"], "contract": co["contract_id"],
                                             "project": co["project_id"], "title": co["title"]})
        if not any(out.values()):
            return {"result": f"nothing matching that was {NOT_FOUND}"}
        return {k: v for k, v in out.items() if v}

    def get_project(self, project: str) -> dict:
        pid = self._project_id(project)
        rows = self.ctx.query("SELECT * FROM api.projects WHERE project_id = %s", (pid,))
        if not rows:
            return {"result": f"that project was {NOT_FOUND}"}
        p = rows[0]
        doc = str(p["document_id"]) if p["document_id"] else None
        prov = self._prov("projects", [pid])
        c = lambda col, kind="text": self._fig(p[col], self._cite(prov, pid, col, p[col], doc), kind)
        contracts = self.list_contracts(project=pid, vendor=None)["contracts"]
        fresh = self.freshness([pid]).get(pid, {})
        return {"project": pid, "name": p["name"], "location": p["location"], "owner": c("owner"),
                "owner_rep": c("owner_rep"), "project_manager": c("pm_name"), "superintendent": c("superintendent"),
                "budget": c("budget", "money"), "start_date": c("start_date", "date"),
                "substantial_completion": c("substantial_completion", "date"),
                "delivery_method": c("delivery_method"), "building_type": c("building_type"),
                "description": c("description"), "contracts": contracts, "freshness": fresh}

    def list_contracts(self, project: str | None = None, vendor: str | None = None) -> dict:
        pid = self._project_id(project, required=False)
        vids = self._vendor_ids(vendor)
        rows = self.ctx.query(
            "SELECT contract_id FROM api.contracts WHERE (%s::text IS NULL OR project_id = %s) "
            "AND (%s::text[] IS NULL OR vendor_id = ANY(%s)) ORDER BY contract_id", (pid, pid, vids, vids))
        if not rows:
            return {"result": f"no contracts {NOT_FOUND}", "contracts": []}
        summaries = self._summaries([r["contract_id"] for r in rows], None)
        return {"contracts": [summaries[r["contract_id"]] for r in rows]}

    def get_contract(self, contract: str, as_of: str | None = None) -> dict:
        cid = _id(CONTRACT_RE, contract)
        if not cid:
            raise ToolError("contract must be a contract ID such as SC-2401-01; use find first")
        when = _parse_as_of(as_of)
        rows = self.ctx.query("SELECT * FROM api.contracts WHERE contract_id = %s", (cid,))
        if not rows:
            return {"result": f"that contract was {NOT_FOUND}"}
        k = rows[0]
        doc = str(k["document_id"])
        prov = self._prov("contracts", [cid])
        c = lambda col, kind="text": self._fig(k[col], self._cite(prov, cid, col, k[col], doc), kind)
        summary = self._summaries([cid], when)[cid]
        cos = self.list_change_orders(contract=cid)["change_orders"]
        out = {"contract": cid, "project": k["project_id"], "vendor": k["vendor_name"], "layout": k["layout"],
               "scope": c("scope"), "executed": c("executed", "date"), "start_date": c("start_date", "date"),
               "original_completion": c("completion", "date"), "payment_terms": c("payment_terms"),
               "retainage": c("retainage_pct", "percent"), "liquidated_damages_per_day": c("ld_per_day", "money"),
               "notice_days_for_claims": c("notice_days", "days"), "warranty_months": c("warranty_months", "text"),
               "figures": summary, "change_orders": cos}
        if when:
            out["figures_as_of"] = when.isoformat()
        return out

    def list_change_orders(self, project: str | None = None, contract: str | None = None,
                           vendor: str | None = None, status: str | None = None) -> dict:
        pid = self._project_id(project, required=False)
        cid = _id(CONTRACT_RE, contract) if contract else None
        if contract and not cid:
            raise ToolError("contract must be a contract ID such as SC-2401-01")
        if status and status.capitalize() not in STATUSES:
            raise ToolError(f"status must be one of {', '.join(STATUSES)}")
        st = status.capitalize() if status else None
        vids = self._vendor_ids(vendor)
        rows = self.ctx.query(
            """SELECT co.*, k.vendor_name, co.document_id::text AS doc
               FROM api.change_orders co JOIN api.contracts k USING (contract_id)
               WHERE (%s::text IS NULL OR co.project_id = %s) AND (%s::text IS NULL OR co.contract_id = %s)
                 AND (%s::text IS NULL OR co.status = %s) AND (%s::text[] IS NULL OR k.vendor_id = ANY(%s))
               ORDER BY co.co_id""", (pid, pid, cid, cid, st, st, vids, vids))
        prov = self._prov("change_orders", [r["co_id"] for r in rows])
        out, by_status = [], {}
        for r in rows:
            key = r["co_id"]
            amount_src = self._cite(prov, key, "amount", r["amount"], r["doc"])
            by_status.setdefault(r["status"], []).append((r["amount"], amount_src))
            out.append({"change_order": key, "contract": r["contract_id"], "project": r["project_id"],
                        "vendor": r["vendor_name"], "title": r["title"],
                        "amount": self._fig(r["amount"], amount_src),
                        "schedule_days": self._fig(r["schedule_days"], self._cite(prov, key, "schedule_days",
                                                                                 r["schedule_days"], r["doc"]), "days"),
                        "status": r["status"],
                        "status_date": self._fig(r["status_date"], self._cite(prov, key, "status_date",
                                                                             r["status_date"], r["doc"]), "date"),
                        "issued": self._fig(r["issued"], self._cite(prov, key, "issued", r["issued"], r["doc"]), "date")})
        totals = {}
        for s, items in by_status.items():
            srcs = [src for _, ss in items for src in ss]
            totals[s] = {"count": len(items), "total": self._fig(sum((a for a, _ in items), Decimal("0")), srcs)}
        result = {"change_orders": out, "totals_by_status": totals}
        if not out:
            result["result"] = f"no change orders {NOT_FOUND}" if (pid or cid or vendor) else "no change orders"
        return result

    def get_change_order(self, change_order: str) -> dict:
        co = _id(CO_RE, change_order)
        if not co:
            raise ToolError("change_order must be an ID such as CO-2401-003; use find or list_change_orders first")
        rows = self.ctx.query("SELECT co.*, co.document_id::text AS doc, k.vendor_name FROM api.change_orders co "
                              "JOIN api.contracts k USING (contract_id) WHERE co.co_id = %s", (co,))
        if not rows:
            return {"result": f"that change order was {NOT_FOUND}"}
        r = rows[0]
        prov = self._prov("change_orders", [co])
        c = lambda col, kind="text": self._fig(r[col], self._cite(prov, co, col, r[col], r["doc"]), kind)
        lines = self.ctx.query("SELECT item, description, quantity, unit, unit_price, amount FROM api.co_line_items "
                               "WHERE co_id = %s ORDER BY item", (co,))
        lprov = self._prov("co_line_items", [f"{co}/{int(ln['item'])}" for ln in lines])
        title_src = self._cite(prov, co, "title", None, r["doc"])
        return {"change_order": co, "contract": r["contract_id"], "project": r["project_id"], "vendor": r["vendor_name"],
                "title": r["title"], "reason": c("reason_category"),
                "description": self._fig(r["description"], title_src, "text"),
                "amount": c("amount", "money"), "schedule_days": c("schedule_days", "days"), "status": c("status"),
                "status_date": c("status_date", "date"), "decided_by": c("decided_by"),
                "rejection_reason": c("rejection_reason"), "issued": c("issued", "date"),
                "contract_value_before": c("contract_value_prior", "money"),
                "revised_contract_value": c("revised_contract_value", "money"),
                "revised_completion": c("revised_completion", "date"),
                "counts_toward_current_value": r["status"] == "Approved",
                "line_items": [{"item": int(ln["item"]), "description": ln["description"],
                                "quantity": str(ln["quantity"]) if ln["quantity"] is not None else None,
                                "unit": ln["unit"],
                                "unit_price": format_money(ln["unit_price"]),
                                "amount": self._fig(ln["amount"], self._cite(lprov, f"{co}/{int(ln['item'])}", "amount",
                                                                             ln["amount"], r["doc"]))}
                               for ln in lines]}

    def get_sov_lines(self, contract: str) -> dict:
        cid = _id(CONTRACT_RE, contract)
        if not cid:
            raise ToolError("contract must be a contract ID such as SC-2401-01")
        rows = self.ctx.query("SELECT item, description, quantity, unit, unit_price, amount, document_id::text AS doc "
                              "FROM api.sov_lines WHERE contract_id = %s", (cid,))
        if not rows:
            return {"result": f"that schedule of values was {NOT_FOUND}"}
        rows.sort(key=lambda r: _item_key(r["item"]))
        prov = self._prov("sov_lines", [f"{cid}/{r['item']}" for r in rows])
        lines, all_src = [], []
        for r in rows:
            src = self._cite(prov, f"{cid}/{r['item']}", "amount", r["amount"], r["doc"])
            all_src += src
            lines.append({"item": r["item"], "description": r["description"],
                          "quantity": str(r["quantity"]) if r["quantity"] is not None else None, "unit": r["unit"],
                          "unit_price": format_money(r["unit_price"]), "amount": self._fig(r["amount"], src)})
        total = sum((r["amount"] for r in rows), Decimal("0"))
        return {"contract": cid, "lines": lines, "line_count": len(lines), "total": self._fig(total, all_src)}

    def search_contract_text(self, query: str, project: str | None = None, contract: str | None = None,
                             doc_type: str | None = None) -> dict:
        pid = self._project_id(project, required=False)
        cid = _id(CONTRACT_RE, contract) if contract else None
        with project_scope(self.ctx.conn, self.ctx.allowed_projects) as scoped:
            hits = search(scoped, query, self.ctx.embedder, k=5, project_ids=[pid] if pid else None,
                          contract_ids=[cid] if cid else None, doc_types=[doc_type] if doc_type else None)
        docs = self.docs()
        out = []
        for h in hits:
            if h.document_id not in docs:
                continue
            text = h.text if len(h.text) <= SEARCH_TEXT_CHARS else h.text[:SEARCH_TEXT_CHARS] + " ..."
            src = self.ctx.registry.add(docs[h.document_id], h.page_start, h.page_end, text=text)
            out.append({"cite": src.sid, "document": docs[h.document_id].doc_number, "project": h.project_id,
                        "contract": h.contract_id, "change_order": h.co_id, "section": h.section_title,
                        "about": h.context, "text": text})
        if not out:
            return {"result": f"no matching wording {NOT_FOUND}", "passages": []}
        return {"passages": out}

    # -- computed figures -----------------------------------------------------------

    def _summaries(self, contract_ids: list[str], as_of: dt.date | None) -> dict[str, dict]:
        """Original, approved, pending and current value per contract, each cited.

        Figures come from the database's own views (api.contract_summary, or
        api.contract_summary_as_of for a date). The citations list the
        documents they are computed from: the contract's own value line and
        every change order that counts, and for the current value the latest
        approved change order's "new subcontract sum" line when it matches."""
        if as_of:
            rows = self.ctx.query("SELECT contract_id, project_id, vendor_name, original_value, approved_change_total, "
                                  "pending_change_total, contract_value AS current_value, original_completion, "
                                  "completion AS current_completion, document_id::text AS doc "
                                  "FROM api.contract_summary_as_of(%s) WHERE contract_id = ANY(%s)",
                                  (as_of, contract_ids))
            status = {r["co_id"]: r["status"] for r in self.ctx.query(
                """SELECT DISTINCT ON (co_id) co_id, status FROM api.co_status_events WHERE status_date <= %s
                   ORDER BY co_id, status_date DESC, CASE status WHEN 'Pending' THEN 1 ELSE 0 END""", (as_of,))}
        else:
            rows = self.ctx.query("SELECT contract_id, project_id, vendor_name, original_value, approved_change_total, "
                                  "pending_change_total, current_contract_value AS current_value, original_completion, "
                                  "current_completion, document_id::text AS doc FROM api.contract_summary "
                                  "WHERE contract_id = ANY(%s)", (contract_ids,))
            status = None
        cos = self.ctx.query("SELECT co_id, contract_id, amount, status, status_date, revised_contract_value, "
                             "revised_completion, document_id::text AS doc FROM api.change_orders "
                             "WHERE contract_id = ANY(%s) ORDER BY status_date NULLS LAST, co_id", (contract_ids,))
        kprov = self._prov("contracts", contract_ids)
        cprov = self._prov("change_orders", [c["co_id"] for c in cos])
        out = {}
        for r in rows:
            cid = r["contract_id"]
            mine = [c for c in cos if c["contract_id"] == cid]
            st = (lambda c: status.get(c["co_id"])) if status is not None else (lambda c: c["status"])
            approved = [c for c in mine if st(c) == "Approved"]
            pending = [c for c in mine if st(c) == "Pending"]
            value_src = self._cite(kprov, cid, "contract_value", r["original_value"], r["doc"])
            done_src = self._cite(kprov, cid, "completion", r["original_completion"], r["doc"])
            appr_src = [s for c in approved for s in self._cite(cprov, c["co_id"], "amount", c["amount"], c["doc"])]
            pend_src = [s for c in pending for s in self._cite(cprov, c["co_id"], "amount", c["amount"], c["doc"])]
            current_src, completion_src = value_src + appr_src, done_src + appr_src
            if approved:
                last = approved[-1]
                if last["revised_contract_value"] == r["current_value"]:
                    current_src = self._cite(cprov, last["co_id"], "revised_contract_value",
                                             last["revised_contract_value"], last["doc"]) + current_src
                if last["revised_completion"] == r["current_completion"]:
                    completion_src = self._cite(cprov, last["co_id"], "revised_completion",
                                                last["revised_completion"], last["doc"]) + completion_src
            out[cid] = {"contract": cid, "project": r["project_id"], "vendor": r["vendor_name"],
                        "original_value": self._fig(r["original_value"], value_src),
                        "approved_change_total": self._fig(r["approved_change_total"], appr_src or value_src),
                        "approved_change_orders": [c["co_id"] for c in approved],
                        "pending_change_total": self._fig(r["pending_change_total"], pend_src or value_src),
                        "pending_change_orders": [c["co_id"] for c in pending],
                        "current_value": self._fig(r["current_value"], current_src),
                        "original_completion": self._fig(r["original_completion"], done_src, "date"),
                        "current_completion": self._fig(r["current_completion"], completion_src, "date")}
        return out

    def freshness(self, project_ids: list[str]) -> dict[str, dict]:
        with project_scope(self.ctx.conn, self.ctx.allowed_projects) as scoped:
            fresh = freshness(scoped)
        return {pid: {"last_published": f.last_published_at.date().isoformat() if f.last_published_at else None,
                      "documents_waiting_in_review": f.documents_waiting}
                for pid, f in fresh.items() if pid in project_ids}


def _parse_as_of(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ToolError("as_of must be a date as YYYY-MM-DD") from exc


def _item_key(item: str):
    parts = re.findall(r"\d+|\D+", str(item))
    return [int(p) if p.isdigit() else p for p in parts]


def _best(text: str, rows: list[dict], hay) -> dict | None:
    scored = sorted(((_match(text, hay(r)), i, r) for i, r in enumerate(rows)), key=lambda t: (-t[0], t[1]))
    if scored and scored[0][0] and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][2]
    return None


def _projects_in(result) -> set[str]:
    """Every project ID that appears anywhere in a tool result (for the leak check)."""
    return set(PROJECT_RE.findall(json.dumps(result, default=str))) | \
        {f"PRJ-{m}" for m in re.findall(r"\b(?:SC|CO)-(\d{4})-", json.dumps(result, default=str))}
