"""What is already published, as the checks and the publisher need it.

The change order checks compare a CO's printed figures with what is already
in the database: its contract's original value and completion date, and the
change orders approved on that contract before this one was issued. The
vendor master resolves a printed vendor name, license or ID to one vendor.

A dry run keeps the ledger in memory; a database run loads it from the pm
tables first (Ledger.from_db) and adds to it as documents are published, so
the checks see the same thing either way.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal

from pm_advisor.ingest.normalize import name_key


@dataclass
class VendorFact:
    vendor_id: str
    canonical_name: str
    aliases: set[str] = field(default_factory=set)
    license: str | None = None

    def keys(self) -> set[str]:
        return {name_key(self.canonical_name)} | {name_key(a) for a in self.aliases}


@dataclass
class ContractFact:
    contract_id: str
    project_id: str
    vendor_id: str
    contract_value: Decimal
    completion: dt.date | None
    document_id: str | None = None


@dataclass
class ChangeOrderFact:
    co_id: str
    project_id: str
    contract_id: str
    amount: Decimal
    schedule_days: int
    status: str
    status_date: dt.date | None
    issued: dt.date | None
    document_id: str | None = None


@dataclass
class VendorResolution:
    vendor_id: str | None
    new: bool = False
    conflict: str | None = None
    how: str = ""


def mint_vendor_id(name: str) -> str:
    """A stable ID for a vendor whose documents print none: VNDR- and its
    name key, e.g. VNDR-TERRAFIRM-EXCAVATION-GRADING."""
    return "VNDR-" + re.sub(r"\s+", "-", name_key(name).upper())[:60]


@dataclass
class Ledger:
    projects: set[str] = field(default_factory=set)
    contracts: dict[str, ContractFact] = field(default_factory=dict)
    change_orders: dict[str, ChangeOrderFact] = field(default_factory=dict)
    vendors: dict[str, VendorFact] = field(default_factory=dict)

    # -- vendors ----------------------------------------------------------
    def resolve_vendor(self, name: str | None, printed_id: str | None = None,
                       license: str | None = None) -> VendorResolution:
        """Printed vendor ID first, then license number, then name."""
        key = name_key(name)
        if printed_id:
            v = self.vendors.get(printed_id)
            if v is None:
                return VendorResolution(printed_id, new=True, how="printed vendor ID")
            if key and key not in v.keys():
                return VendorResolution(printed_id, conflict=(
                    f"vendor ID {printed_id} belongs to {v.canonical_name}, but the document names {name}"),
                    how="printed vendor ID")
            return VendorResolution(printed_id, how="printed vendor ID")
        if license:
            lic = re.sub(r"\s+", " ", license).strip().upper()
            hits = [v for v in self.vendors.values() if v.license and v.license.upper() == lic]
            if len(hits) == 1:
                v = hits[0]
                if key and key not in v.keys():
                    return VendorResolution(v.vendor_id, conflict=(
                        f"license {license} belongs to {v.canonical_name}, but the document names {name}"),
                        how="license")
                return VendorResolution(v.vendor_id, how="license")
        hits = [v for v in self.vendors.values() if key and key in v.keys()]
        if len(hits) == 1:
            if license and hits[0].license and hits[0].license.upper() != license.upper():
                return VendorResolution(hits[0].vendor_id, conflict=(
                    f"{name} is on file with license {hits[0].license}, the document shows {license}"),
                    how="name")
            return VendorResolution(hits[0].vendor_id, how="name")
        if len(hits) > 1:
            return VendorResolution(None, conflict=f"{name} matches {len(hits)} vendors on file", how="name")
        if not key:
            return VendorResolution(None, conflict="no vendor name", how="name")
        vid = mint_vendor_id(name)
        if vid in self.vendors:     # a different name with the same key can't happen; be safe
            return VendorResolution(None, conflict=f"vendor ID {vid} is already used", how="name")
        return VendorResolution(vid, new=True, how="new from name")

    def add_vendor(self, vendor_id: str, name: str, license: str | None) -> None:
        v = self.vendors.get(vendor_id)
        if v is None:
            self.vendors[vendor_id] = VendorFact(vendor_id, name, {name}, license)
        else:
            v.aliases.add(name)
            v.license = v.license or license

    # -- change orders ----------------------------------------------------
    def approved_before(self, contract_id: str, on_or_before: dt.date | None,
                        exclude: str | None = None) -> tuple[Decimal, int]:
        """Sum of amounts and of days of the COs on a contract approved on or
        before a date (the 'previously approved' figures a CO prints)."""
        total, days = Decimal("0"), 0
        for co in self.change_orders.values():
            if co.contract_id != contract_id or co.co_id == exclude or co.status != "Approved":
                continue
            if on_or_before is not None and co.status_date is not None and co.status_date > on_or_before:
                continue
            total += co.amount
            days += co.schedule_days
        return total, days

    def contract_value_as_of(self, contract_id: str, as_of: dt.date) -> Decimal | None:
        """Original value plus the COs approved on or before as_of, the same
        rule as api.contract_summary_as_of in the database."""
        c = self.contracts.get(contract_id)
        if c is None:
            return None
        total, _ = self.approved_before(contract_id, as_of)
        return c.contract_value + total

    def current(self, contract_id: str) -> tuple[Decimal, dt.date | None] | None:
        c = self.contracts.get(contract_id)
        if c is None:
            return None
        total, days = self.approved_before(contract_id, None)
        completion = c.completion + dt.timedelta(days=days) if c.completion else None
        return c.contract_value + total, completion

    # -- database -----------------------------------------------------------
    @classmethod
    def from_db(cls, conn) -> "Ledger":
        led = cls()
        led.projects = {r[0] for r in conn.execute("SELECT project_id FROM pm.projects")}
        for vid, name, aliases, lic in conn.execute(
                "SELECT vendor_id, canonical_name, aliases, license FROM pm.vendors"):
            led.vendors[vid] = VendorFact(vid, name, set(aliases or []), lic)
        for row in conn.execute(
                """SELECT contract_id, project_id, vendor_id, contract_value, completion, document_id::text
                   FROM pm.contracts"""):
            led.contracts[row[0]] = ContractFact(*row)
        for row in conn.execute(
                """SELECT co_id, project_id, contract_id, amount, schedule_days, status, status_date,
                          issued, document_id::text FROM pm.change_orders"""):
            led.change_orders[row[0]] = ChangeOrderFact(*row)
        return led
