"""Rows for the step 1 schema, built from one checked extraction.

The same rows are written to the database (pm_advisor.extract.publish) and,
in a dry run, added to the in-memory ledger and scored against the manifest.
Each row carries where its values came from (field_provenance).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pm_advisor.extract.build import Extraction
from pm_advisor.extract.ledger import ChangeOrderFact, ContractFact, Ledger, VendorResolution

LAYOUT = {"subcontract": "A", "work_order": "B"}


def _text(v: str | None) -> str | None:
    return v.rstrip(" .") if v else v


@dataclass
class Provenance:
    table_name: str
    row_key: str
    column_name: str
    page: int
    quoted_span: str


@dataclass
class Records:
    doc_type: str
    project: dict | None = None
    milestones: list[dict] = field(default_factory=list)
    budget_lines: list[dict] = field(default_factory=list)
    vendor: dict | None = None
    contract: dict | None = None
    sov_lines: list[dict] = field(default_factory=list)
    change_order: dict | None = None
    co_line_items: list[dict] = field(default_factory=list)
    status_events: list[tuple[str, object]] = field(default_factory=list)
    provenance: list[Provenance] = field(default_factory=list)


def _prov(rec: Records, ex: Extraction, table: str, key: str, columns: dict[str, str]) -> None:
    """columns: table column -> extraction field."""
    for col, fname in columns.items():
        f = ex.fields[fname]
        if f.present:
            rec.provenance.append(Provenance(table, key, col, f.page, f.quote or f.raw))


def _line_dict(ln, item) -> dict:
    return {"item": item, "description": ln.description, "quantity": ln.quantity, "unit": ln.unit,
            "unit_price": ln.unit_price, "amount": ln.amount, "page": ln.page}


def contract_records(ex: Extraction, project_id: str, vendor: VendorResolution) -> Records:
    rec = Records(ex.doc_type)
    cid = ex["contract_number"]
    name = ex["vendor_name"]
    rec.vendor = {"vendor_id": vendor.vendor_id, "canonical_name": name, "alias": name,
                  "license": ex.get("vendor_license"), "address": ex.get("vendor_address"),
                  "contact": ex.get("vendor_contact"), "phone": ex.get("vendor_phone"),
                  "email": ex.get("vendor_email"), "new": vendor.new}
    rec.contract = {
        "contract_id": cid, "project_id": project_id, "vendor_id": vendor.vendor_id,
        "layout": LAYOUT[ex.doc_type], "scope": _text(ex.get("scope")),
        "contract_value": ex["contract_value"], "executed": ex.get("executed"),
        "start_date": ex.get("start_date"), "completion": ex.get("completion"),
        "payment_terms": _text(ex.get("payment_terms")), "retainage_pct": ex.get("retainage_pct"),
        "ld_per_day": ex.get("ld_per_day"), "notice_days": ex.get("notice_days"),
        "warranty_months": ex.get("warranty_months"),
    }
    _prov(rec, ex, "contracts", cid, {
        "vendor_id": "vendor_name", "scope": "scope", "contract_value": "contract_value",
        "executed": "executed", "start_date": "start_date", "completion": "completion",
        "payment_terms": "payment_terms", "retainage_pct": "retainage_pct", "ld_per_day": "ld_per_day",
        "notice_days": "notice_days", "warranty_months": "warranty_months"})
    for ln in ex.lines:
        rec.sov_lines.append(_line_dict(ln, ln.item))
        rec.provenance.append(Provenance("sov_lines", f"{cid}/{ln.item}", "amount", ln.page,
                                         ln.raw.get("amount", "")))
    return rec


def change_order_records(ex: Extraction, project_id: str, contract_id: str) -> Records:
    rec = Records("change_order")
    co_id = ex["co_number"]
    status = ex["status"]
    rec.change_order = {
        "co_id": co_id, "project_id": project_id, "contract_id": contract_id, "issued": ex.get("issued"),
        "reason_category": _text(ex.get("reason_category")), "title": _text(ex.get("title")),
        "description": ex.get("description"), "amount": ex["amount"],
        "schedule_days": ex.get("schedule_days") or 0, "status": status,
        "status_date": ex.get("status_date") if status != "Pending" else None,
        "decided_by": _text(ex.get("decided_by")) if status != "Pending" else None,
        "rejection_reason": _text(ex.get("rejection_reason")) if status == "Rejected" else None,
        "contract_value_prior": ex.get("contract_value_prior"),
        "revised_contract_value": ex.get("revised_contract_value"),
        "revised_completion": ex.get("revised_completion"),
    }
    _prov(rec, ex, "change_orders", co_id, {
        "issued": "issued", "reason_category": "reason_category", "title": "title", "amount": "amount",
        "schedule_days": "schedule_days", "status": "status", "status_date": "status_date",
        "decided_by": "decided_by", "rejection_reason": "rejection_reason",
        "contract_value_prior": "contract_value_prior", "revised_contract_value": "revised_contract_value",
        "revised_completion": "revised_completion"})
    for ln in ex.lines:
        rec.co_line_items.append(_line_dict(ln, int(ln.item)))
        rec.provenance.append(Provenance("co_line_items", f"{co_id}/{int(ln.item)}", "amount", ln.page,
                                         ln.raw.get("amount", "")))
    # Status history: Pending from the issue date, then the decision.
    if rec.change_order["issued"]:
        rec.status_events.append(("Pending", rec.change_order["issued"]))
    if status != "Pending" and rec.change_order["status_date"]:
        rec.status_events.append((status, rec.change_order["status_date"]))
    return rec


def project_records(ex: Extraction) -> Records:
    rec = Records("project_summary")
    pid = ex["project_number"]
    rec.project = {
        "project_id": pid, "name": ex["name"], "location": ex.get("location"), "owner": ex.get("owner"),
        "owner_rep": ex.get("owner_rep"), "pm_id": ex.get("pm_id"), "pm_name": ex.get("pm_name"),
        "superintendent": ex.get("superintendent"), "budget": ex["budget"],
        "start_date": ex.get("start_date"), "substantial_completion": ex.get("substantial_completion"),
        "delivery_method": ex.get("delivery_method"), "building_type": ex.get("building_type"),
        "description": ex.get("description"),
    }
    _prov(rec, ex, "projects", pid, {
        c: c for c in ("name", "location", "owner", "owner_rep", "pm_id", "pm_name", "superintendent",
                       "budget", "start_date", "substantial_completion", "delivery_method",
                       "building_type", "description")})
    rec.milestones = [{"seq": m.seq, "name": m.name, "milestone_date": m.date, "page": m.page}
                      for m in ex.milestones]
    rec.budget_lines = [{"line_no": b.line_no, "cost_code": b.cost_code, "description": b.description,
                         "budget": b.budget, "committed": b.committed, "page": b.page}
                        for b in ex.budget_lines]
    return rec


def apply_to_ledger(rec: Records, ledger: Ledger, document_id: str | None) -> None:
    """What the database will hold once rec is published."""
    if rec.project:
        ledger.projects.add(rec.project["project_id"])
    if rec.contract:
        v = rec.vendor
        ledger.add_vendor(v["vendor_id"], v["canonical_name"], v["license"])
        c = rec.contract
        ledger.contracts[c["contract_id"]] = ContractFact(
            c["contract_id"], c["project_id"], c["vendor_id"], c["contract_value"], c["completion"], document_id)
    if rec.change_order:
        co = rec.change_order
        ledger.change_orders[co["co_id"]] = ChangeOrderFact(
            co["co_id"], co["project_id"], co["contract_id"], co["amount"], co["schedule_days"], co["status"],
            co["status_date"], co["issued"], document_id)
