"""Step 4, the review screen, driven like a browser against the in-memory store.

The sample PDFs go through steps 2 and 3 with three planted errors (see
pm_advisor.review.demo): a subcontract sum read wrong, a schedule of values
line read wrong, and a change order filed under the wrong project. No
database: tests/test_review_db.py runs the same flow on Postgres.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from pathlib import Path

import pytest

from pm_advisor.review import corrections as corr
from pm_advisor.review.corrections import Correction
from pm_advisor.review.demo import PlantedExtractor, demo_library
from pm_advisor.review.memory import MemoryStore
from pm_advisor.review.service import ReviewService
from pm_advisor.review.web import LocalPdfStore, ReviewApp, business_days_since, header_identity

from .ingest_helpers import PROJECTS_CSV
from .review_helpers import PM, REVIEWER, ROLES, SECOND, Browser, doc_link

SC1 = "SC-2401-01_TerraFirm-Excavation.pdf"
CO1 = "CO-2401-001_Approved.pdf"
SC_ROOF = "SC-2402-01_Pinnacle-Roofing.pdf"
MISFILED = "CO-2401-003_Pending.pdf"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = demo_library(tmp_path_factory.mktemp("library"))
    return MemoryStore.from_folder(root, PROJECTS_CSV, PlantedExtractor()), root


@pytest.fixture
def store(built):
    return copy.deepcopy(built[0])


def make_app(store, root, threshold=Decimal("100000")):
    service = ReviewService(store, ROLES, threshold)
    return ReviewApp(service, header_identity(), LocalPdfStore(root), secret=b"test-secret")


@pytest.fixture
def app(store, built):
    return make_app(store, built[1])


def state(store, name):
    return next(d for d in store.docs.values() if Path(d.source_uri).name == name)


def test_the_planted_errors_wait_in_the_queue(app):
    html = Browser(app, REVIEWER).page("/")
    for name in (SC1, CO1, SC_ROOF, MISFILED):
        doc_link(html, name)
    assert "5 documents waiting" in html
    assert "figures appear word for word on their page: contract_value" in html
    assert "path says PRJ-2402, page 1 says PRJ-2401" in html


def test_a_planted_wrong_value_is_fixed_approved_twice_and_published(app, store):
    me, other = Browser(app, REVIEWER), Browser(app, SECOND)
    link = doc_link(me.page("/"), SC1)

    # The screen shows the failed checks, flags the field and shows the printed value on the page.
    html = me.page(link)
    assert "2 of" in html and "checks fail" in html
    assert "schedule total = contract value" in html
    assert '<tr class="flag focus"><th scope="row">contract value' in html
    assert "<mark>Contractor shall pay Subcontractor for performance of the Work the sum of $1,245,000.00" in html
    assert f'src="{link}/page/1.png?field=contract_value"' in html

    # The reviewer types the printed value; the quote follows it to the printed line.
    form = me.form_of(html, f"{link}/save")
    form["f:contract_value:value"] = "$1,245,000.00"
    status, _, body = me.post(f"{link}/save", form)
    html = body.decode()
    assert status == "200 OK" and "Saved 1 correction" in html
    assert "checks pass on the corrected figures" in html
    fix = state(store, SC1).corrections["contract_value"]
    assert fix.value["value"] == "$1,245,000.00" and "$1,245,000.00" in fix.value["quote"]
    assert fix.model_value["value"] == "$1,254,000.00" and fix.corrected_by == REVIEWER

    # Over $100,000, so a second PM Controls Manager has to approve.
    status, _, body = me.post(f"{link}/approve", me.form_of(html, f"{link}/approve"))
    assert "A second PM Controls Manager needs to approve" in body.decode()
    assert state(store, SC1).status == "in_review" and "SC-2401-01" not in store.ledger_.contracts
    status, _, body = me.post(f"{link}/approve", me.form_of(me.page(link), f"{link}/approve"))
    assert status.startswith("422") and "already approved" in body.decode()

    status, _, body = other.post(f"{link}/approve", other.form_of(other.page(link), f"{link}/approve"))
    html = body.decode()
    assert status == "200 OK" and "Published" in html
    assert "Also waiting on this contract: CO-2401-001_Approved.pdf" in html

    # Published with the corrected value, saved as ground truth, every step audited.
    assert state(store, SC1).status == "published"
    assert store.ledger_.contracts["SC-2401-01"].contract_value == Decimal("1245000.00")
    gt = store.ground_truth[state(store, SC1).document_id]
    assert gt["output"]["contract_value"]["value"] == "$1,245,000.00"
    assert gt["corrected_paths"] == ["contract_value"] and gt["reviewed_by"] == [REVIEWER, SECOND]
    actions = [(a.actor, a.action, a.target) for a in state(store, SC1).actions]
    assert actions == [(REVIEWER, "correct", "contract_value"), (REVIEWER, "approve", None),
                       (SECOND, "approve", None), (SECOND, "publish", None)]
    first = state(store, SC1).actions[0]
    assert (first.old_value["value"], first.new_value["value"]) == ("$1,254,000.00", "$1,245,000.00")
    assert first.at is not None
    assert SC1 not in me.page("/")

    # The change order that waited on the contract now passes as it was read.
    link = doc_link(me.page("/"), CO1)
    html = me.page(link)
    assert "checks pass on the corrected figures" in html
    status, _, body = me.post(f"{link}/approve", me.form_of(html, f"{link}/approve"))
    assert "Published" in body.decode()
    assert store.ledger_.change_orders["CO-2401-001"].status == "Approved"
    assert store.ledger_.contract_value_as_of("SC-2401-01", __import__("datetime").date(2025, 4, 18)) == \
        Decimal("1400325.00")


def test_a_table_cell_is_corrected(store, built):
    app = make_app(store, built[1], threshold=Decimal("1000000"))
    me = Browser(app, REVIEWER)
    link = doc_link(me.page("/"), SC_ROOF)
    html = me.page(link)
    assert "lines sum to the total" in html and '<h3 class="flag">Lines' in html
    form = me.form_of(html, f"{link}/save")
    assert form["c:lines/3/amount"] == "$205,360.00"
    form["c:lines/3/amount"] = "$250,360.00"
    html = me.post(f"{link}/save", form)[2].decode()
    assert "checks pass on the corrected figures" in html
    html = me.post(f"{link}/approve", me.form_of(html, f"{link}/approve"))[2].decode()
    assert "Published" in html          # under this threshold one approval is enough
    assert store.ground_truth[state(store, SC_ROOF).document_id]["output"]["lines"][2]["amount"] == "$250,360.00"


def test_a_value_the_document_does_not_print_is_never_published(app, store):
    me = Browser(app, REVIEWER)
    link = doc_link(me.page("/"), SC1)
    form = me.form_of(me.page(link), f"{link}/save")
    form["f:contract_value:value"] = "$1,200,000.00"
    html = me.post(f"{link}/save", form)[2].decode()
    assert "contract_value &#x27;$1,200,000.00&#x27; on page 1" in html
    assert 'class="primary" disabled' in html
    status, _, body = me.post(f"{link}/approve", me.form_of(html, f"{link}/approve"))
    assert status.startswith("422") and "check(s) still fail" in body.decode()
    assert state(store, SC1).status == "in_review" and not store.ground_truth


def test_a_new_correction_resets_the_approvals(app, store):
    me, other = Browser(app, REVIEWER), Browser(app, SECOND)
    link = doc_link(me.page("/"), SC1)
    form = me.form_of(me.page(link), f"{link}/save")
    form["f:contract_value:value"] = "$1,245,000.00"
    me.post(f"{link}/save", form)
    me.post(f"{link}/approve", me.form_of(me.page(link), f"{link}/approve"))
    form = other.form_of(other.page(link), f"{link}/save")
    form["f:payment_terms:value"] = form["f:payment_terms:value"] + " "    # whitespace only: no change
    assert "Nothing changed" in other.post(f"{link}/save", form)[2].decode()
    form["f:vendor_contact:value"] = "Ortega"
    other.post(f"{link}/save", form)
    html = other.post(f"{link}/approve", other.form_of(other.page(link), f"{link}/approve"))[2].decode()
    assert "needs to approve it too" in html and state(store, SC1).status == "in_review"


def test_only_the_pm_controls_manager_role_gets_in(app, store):
    assert Browser(app, None).get("/")[0].startswith("401")
    pm = Browser(app, PM)
    assert pm.get("/")[0].startswith("403")
    doc = state(store, SC1).document_id
    assert pm.get(f"/doc/{doc}")[0].startswith("403")
    assert pm.get(f"/doc/{doc}/page/1.png")[0].startswith("403")
    me = Browser(app, REVIEWER)
    form = me.form_of(me.page(f"/doc/{doc}"), f"/doc/{doc}/approve")
    assert pm.post(f"/doc/{doc}/reject", {**form, "note": "no"})[0].startswith("403")
    assert state(store, SC1).status == "in_review" and not state(store, SC1).actions


def test_forms_need_their_token_and_the_current_version(app, store):
    me, other = Browser(app, REVIEWER), Browser(app, SECOND)
    link = doc_link(me.page("/"), SC1)
    stale = me.form_of(me.page(link), f"{link}/save")
    assert me.post(f"{link}/save", {**stale, "csrf": "forged"})[0].startswith("403")
    # Another reviewer saves first; the older form is refused and nothing is written.
    fresh = other.form_of(other.page(link), f"{link}/save")
    fresh["f:vendor_contact:value"] = "Ortega"
    other.post(f"{link}/save", fresh)
    stale["f:contract_value:value"] = "$1,245,000.00"
    status, _, body = me.post(f"{link}/save", stale)
    assert status.startswith("409") and "Someone changed this document" in body.decode()
    assert set(state(store, SC1).corrections) == {"vendor_contact"}


def test_reject_needs_a_reason_and_takes_the_file_out_for_good(app, store):
    me = Browser(app, REVIEWER)
    link = doc_link(me.page("/"), SC1)
    form = me.form_of(me.page(link), f"{link}/reject")
    status, _, body = me.post(f"{link}/reject", {**form, "note": "  "})
    assert status.startswith("422") and "Say why" in body.decode()
    me.post(f"{link}/reject", {**form, "note": "Duplicate scan; the signed copy is coming"})
    s = state(store, SC1)
    assert s.status == "rejected" and SC1 not in me.page("/")
    assert (s.actions[-1].action, s.actions[-1].note) == ("reject", "Duplicate scan; the signed copy is coming")
    assert "Save corrections" not in me.page(link)       # closed documents are read-only


def test_a_misfiled_document_is_given_its_project(app, store):
    me = Browser(app, REVIEWER)
    link = doc_link(me.page("/"), MISFILED)
    html = me.page(link)
    assert "Why it stopped: matching" in html and "haven't been read" in html
    form = me.form_of(html, f"{link}/reassign")
    assert form["project_id"] == "PRJ-2401"           # the candidate from page 1 comes first
    bad = {**form, "project_id": "PRJ-2402", "contract_id": "SC-2401-04", "co_id": "CO-2401-003"}
    status, _, body = me.post(f"{link}/reassign", bad)
    assert status.startswith("422") and "SC-2401-04 belongs to PRJ-2401, not PRJ-2402" in body.decode()
    good = {**form, "contract_id": "sc-2401-04", "co_id": "CO-2401-003", "note": "misfiled under Willow Creek"}
    assert "goes back to the pipeline" in me.post(f"{link}/reassign", good)[2].decode()
    s = state(store, MISFILED)
    assert (s.status, s.project_id, s.contract_id, s.co_id, s.match_method) == (
        "matched", "PRJ-2401", "SC-2401-04", "CO-2401-003", "reviewer")
    a = s.actions[-1]
    assert (a.action, a.old_value["project_id"], a.new_value["project_id"]) == ("reassign", None, "PRJ-2401")
    assert MISFILED not in me.page("/")


def test_document_text_is_shown_escaped_and_scripts_are_blocked(built, tmp_path):
    def plant(out):
        out["vendor_contact"] = {"value": "<script>alert(1)</script>", "page": 1, "quote": "<img src=x>"}
        out["contract_value"]["value"] = "$1,254,000.00"
    root = built[1]
    store = MemoryStore.from_folder(root, PROJECTS_CSV,
                                    PlantedExtractor({"SC-2401-01_TerraFirm-Excavation": plant}))
    browser = Browser(make_app(store, root), REVIEWER)
    status, headers, body = browser.get(f"/doc/{state(store, SC1).document_id}")
    html = body.decode()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "<script" not in html and "<img src=x" not in html
    assert "script-src" not in headers["Content-Security-Policy"]
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY"


def test_the_source_page_is_rendered_with_the_value_boxed(app, store, built):
    doc = state(store, SC1)
    status, headers, body = Browser(app, REVIEWER).get(f"/doc/{doc.document_id}/page/1.png",
                                                       "field=contract_value")
    assert status == "200 OK" and headers["Content-Type"] == "image/png" and body[:8] == b"\x89PNG\r\n\x1a\n"
    assert Browser(app, REVIEWER).get(f"/doc/{doc.document_id}/page/99.png")[0].startswith("404")
    pdfs = LocalPdfStore(built[1])
    assert pdfs.path_for("../" + doc.source_uri, doc.sha256) is None
    assert pdfs.path_for(doc.source_uri, "0" * 64) is None           # wrong file at that path
    assert pdfs.path_for(doc.source_uri, doc.sha256) is not None


# -- the rules on their own ----------------------------------------------------------------

def test_second_review_is_for_large_money_corrections_only():
    big = Correction("contract_value", {"value": "$1,245,000.00", "page": 1, "quote": ""},
                     {"value": "$1,254,000.00", "page": 1, "quote": ""})
    small = Correction("lines/2/amount", "$9,800.00", "$8,900.00")
    text = Correction("vendor_contact", {"value": "Luis Ortega", "page": 1, "quote": ""}, {"value": "L Ortega"})
    got = corr.needs_second_review("subcontract", {c.path: c for c in (big, small, text)}, Decimal("100000"))
    assert got == ["contract_value"]
    assert corr.needs_second_review("subcontract", {small.path: small}, Decimal("5000")) == ["lines/2/amount"]


def test_paths_are_checked_against_the_schema():
    assert corr.check_path("change_order", "lines/1/amount") == ("lines", 1, "amount")
    for bad in ("budget_lines/1/budget", "lines/0/amount", "lines/1/page", "../x", "contract_value/1/x"):
        with pytest.raises(corr.CorrectionError):
            corr.check_path("subcontract", bad)


def test_failed_checks_point_at_their_fields():
    assert corr.related_fields("subcontract", "schedule total = contract value", "") == {
        "contract_value", "schedule_total"}
    assert "contract_value" in corr.related_fields(
        "subcontract", "figures appear word for word on their page", "contract_value '$1' on page 1")


def test_business_days_skip_weekends():
    import datetime as dt
    friday = dt.datetime(2026, 12, 18, 16, tzinfo=dt.timezone.utc)
    assert business_days_since(friday, dt.date(2026, 12, 21)) == 1          # Monday
    assert business_days_since(friday, dt.date(2026, 12, 23)) == 3
