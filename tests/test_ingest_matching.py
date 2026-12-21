"""Stages 3 and 4: every sample PDF is sorted and lands on the right project
and contract, and a file goes live on its own only when its folder and its
text agree. No database needed.
"""

from collections import Counter

import pytest

from pm_advisor.evals.matching import expected_from_manifest, score_matching
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.pipeline import ingest_folder

from .ingest_helpers import H, SAMPLE_DIR, W, copy_library, copy_sample, known_projects, manifest
from .pdfgen import write_pdf

CO_3 = f"{H}/03_change-orders/CO-2401-003_Pending.pdf"     # PRJ-2401, contract SC-2401-04
SC_1 = f"{H}/02_contracts/SC-2401-01_TerraFirm-Excavation.pdf"
SC_4 = f"{H}/02_contracts/SC-2401-04_Evergreen-Mechanical.pdf"


@pytest.fixture(scope="module")
def sample_run():
    return ingest_folder(SAMPLE_DIR, known_projects())


def by_path(results):
    return {r.rel_path: r for r in results}


# --- the 39 sample PDFs -------------------------------------------------------

def test_all_39_land_on_the_right_project_and_contract(sample_run):
    score = score_matching(sample_run, expected_from_manifest(manifest()))
    assert score.errors == []
    assert score.wrong_auto == []
    assert (score.total, score.matched, score.classified) == (39, 39, 39)
    assert score.project_match == 1.0
    assert score.passed


def test_document_types_and_layouts(sample_run):
    kinds = Counter((r.doc_type, r.classification.layout_variant) for r in sample_run)
    assert kinds == {("project_summary", None): 5, ("subcontract", "A"): 16,
                     ("work_order", "B"): 3, ("change_order", None): 15}


def test_change_orders_link_to_their_contract(sample_run):
    want = {co["co_number"]: (p["project_number"], c["contract_number"])
            for p in manifest()["projects"] for c in p["contracts"] for co in c["change_orders"]}
    got = {r.co_id: (r.project_id, r.contract_id) for r in sample_run if r.doc_type == "change_order"}
    assert got == want


def test_order_in_the_folder_does_not_matter(tmp_path):
    # Change orders before contracts in one run: they wait, then link.
    copy_library(tmp_path)
    cat = known_projects()
    results = ingest_folder(tmp_path, cat)
    assert {r.status for r in results} == {"matched"}


# --- disagreements go to review, never live ------------------------------------

def assert_review(res, reason_part):
    assert res.status == "in_review", res.reasons
    assert res.project_id is None and res.contract_id is None and res.co_id is None
    assert any(reason_part in r for r in res.reasons), res.reasons


def test_file_in_the_wrong_project_folder_goes_to_review(tmp_path):
    copy_library(tmp_path)
    (tmp_path / CO_3).unlink()
    wrong = f"{W}/03_change-orders/CO-2401-003_Pending.pdf"
    copy_sample(CO_3, tmp_path, wrong)
    results = by_path(ingest_folder(tmp_path, known_projects()))
    res = results[wrong]
    assert_review(res, "path says PRJ-2402, page 1 says PRJ-2401")
    assert [c.project_id for c in res.match.candidates][:2] == ["PRJ-2401", "PRJ-2402"]
    # The other 38 still go through, and nothing is matched to a wrong project.
    others = [r for p, r in results.items() if p != wrong]
    assert len(others) == 38 and all(r.status == "matched" for r in others)
    score = score_matching(results.values(), {
        k: v for k, v in expected_from_manifest(manifest()).items() if k != CO_3})
    assert score.wrong_auto == []


def test_file_name_with_another_contract_number_goes_to_review(tmp_path):
    copy_sample(SC_1, tmp_path, f"{H}/02_contracts/SC-2401-02_TerraFirm-Excavation.pdf")
    [res] = ingest_folder(tmp_path, known_projects())
    assert_review(res, "file name says SC-2401-02, page 1 says SC-2401-01")


def test_file_outside_any_project_folder_goes_to_review(tmp_path):
    copy_sample(SC_1, tmp_path, "scan_0042.pdf")
    [res] = ingest_folder(tmp_path, known_projects())
    assert_review(res, "no project number in the path; page 1 says PRJ-2401")
    assert res.match.method == "text_ids"
    assert res.match.candidates[0].project_id == "PRJ-2401"


def test_change_order_in_the_contracts_folder_goes_to_review(tmp_path):
    copy_sample(SC_4, tmp_path)
    copy_sample(CO_3, tmp_path, f"{H}/02_contracts/CO-2401-003_Pending.pdf")
    results = ingest_folder(tmp_path, known_projects())
    co = next(r for r in results if "CO-2401-003" in r.rel_path)
    assert co.classification.doc_type == "change_order"
    assert_review(co, "folder and file name suggest different document types")


def test_change_order_saved_under_a_contract_name_goes_to_review(tmp_path):
    copy_sample(CO_3, tmp_path, f"{H}/02_contracts/SC-2401-04_Evergreen-Mechanical-VE.pdf")
    [res] = ingest_folder(tmp_path, known_projects())
    assert res.classification.doc_type == "change_order"
    assert_review(res, "title says change_order, folder or file name says contract")


def test_no_project_number_anywhere_gives_fuzzy_candidates_only(tmp_path):
    write_pdf(tmp_path / "Inbox" / "letter.pdf", [[
        "SUBCONTRACT AGREEMENT",
        "Project: Riverbend Mixed-Use Residences",
        "Location: 400 Riverfront Drive, Sacramento",
        "Scope of work to be confirmed.",
    ]])
    [res] = ingest_folder(tmp_path, known_projects())
    assert_review(res, "fuzzy candidates only")
    assert res.match.method == "fuzzy"
    assert res.match.candidates and res.match.candidates[0].project_id == "PRJ-2404"


def test_unknown_project_goes_to_review(tmp_path):
    write_pdf(tmp_path / "PRJ-2499_New-Clinic" / "01_project" / "PRJ-2499_Project-Summary.pdf", [[
        "Summit Peak Builders, Inc. | PROJECT SUMMARY Project No. PRJ-2499", "New Clinic"]])
    [res] = ingest_folder(tmp_path, known_projects())
    assert_review(res, "PRJ-2499 is not a known project")


def test_page_one_naming_two_projects_goes_to_review(tmp_path):
    write_pdf(tmp_path / H / "01_project" / "PRJ-2401_Project-Summary-combined.pdf", [[
        "Summit Peak Builders, Inc. | PROJECT SUMMARY", "Project No. PRJ-2401", "See also PRJ-2403"]])
    [res] = ingest_folder(tmp_path, known_projects())
    assert_review(res, "page 1 names more than one project")


def test_document_with_no_known_title_goes_to_review(tmp_path):
    write_pdf(tmp_path / H / "02_contracts" / "RFI-017.pdf", [[
        "REQUEST FOR INFORMATION", "Project No. PRJ-2401", "Question about the footing detail."]])
    [res] = ingest_folder(tmp_path, known_projects())
    assert res.doc_type == "other"
    assert_review(res, "no title found on page 1")


def test_change_order_pointing_at_another_projects_contract_goes_to_review(tmp_path):
    copy_sample(f"{W}/02_contracts/SC-2402-01_Pinnacle-Roofing.pdf", tmp_path)
    write_pdf(tmp_path / H / "03_change-orders" / "CO-2401-009_Pending.pdf", [[
        "CHANGE ORDER", "CO-2401-009 PENDING", "Project No. PRJ-2401",
        "Change Order No. CO-2401-009", "Subcontract No. SC-2402-01"]])
    results = by_path(ingest_folder(tmp_path, known_projects()))
    res = results[f"{H}/03_change-orders/CO-2401-009_Pending.pdf"]
    assert_review(res, "SC-2402-01 belongs to PRJ-2402, not PRJ-2401")


def test_second_copy_of_a_change_order_goes_to_review(tmp_path):
    copy_sample(SC_4, tmp_path)
    copy_sample(CO_3, tmp_path)
    resaved = copy_sample(CO_3, tmp_path, f"{H}/03_change-orders/CO-2401-003_Pending-rev1.pdf")
    resaved.write_bytes(resaved.read_bytes() + b"\n% re-saved\n")   # same content, new hash
    results = by_path(ingest_folder(tmp_path, known_projects()))
    copies = [results[CO_3], results[f"{H}/03_change-orders/CO-2401-003_Pending-rev1.pdf"]]
    # The first one read goes live; a person decides whether the other is a
    # duplicate or a new version.
    assert sorted(r.status for r in copies) == ["in_review", "matched"]
    assert_review(next(r for r in copies if r.status == "in_review"),
                  "CO-2401-003 was already ingested from another file")


# --- a change order waits for its contract -----------------------------------

def test_change_order_waits_for_its_contract_then_links(tmp_path):
    first, second = tmp_path / "run1", tmp_path / "run2"
    copy_sample(CO_3, first)
    cat = known_projects()
    [co] = ingest_folder(first, cat)
    assert co.status == "pending_link"
    assert (co.project_id, co.contract_id, co.co_id) == ("PRJ-2401", "SC-2401-04", "CO-2401-003")
    assert any("waiting for contract SC-2401-04" in r for r in co.match.reasons)

    copy_sample(SC_4, second)
    [sc] = ingest_folder(second, cat)
    assert sc.status == "matched"
    [co] = ingest_folder(first, cat)
    assert co.status == "matched" and co.contract_id == "SC-2401-04"


def test_change_order_whose_contract_is_in_review_keeps_waiting(tmp_path):
    copy_sample(SC_4, tmp_path, f"{W}/02_contracts/SC-2401-04_Evergreen-Mechanical.pdf")  # misfiled
    copy_sample(CO_3, tmp_path)
    results = by_path(ingest_folder(tmp_path, known_projects()))
    assert results[CO_3].status == "pending_link"


def test_empty_project_list_sends_everything_to_review(tmp_path):
    copy_sample(SC_1, tmp_path)
    [res] = ingest_folder(tmp_path, Catalog())
    assert_review(res, "PRJ-2401 is not a known project")
