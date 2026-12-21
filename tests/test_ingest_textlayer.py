"""Stage 2: the text layer comes back whole, page by page, with tables.

No database needed.
"""

from decimal import Decimal

import pytest

from pm_advisor.evals.matching import expected_from_manifest, line_table, score_tables
from pm_advisor.ingest.pipeline import ingest_folder, read_and_classify
from pm_advisor.ingest.textlayer import Page, Row, Table, join_tables, read_pdf

from .ingest_helpers import N, SAMPLE_DIR, known_projects, manifest
from .pdfgen import write_pdf

ALL_PDFS = sorted(SAMPLE_DIR.rglob("*.pdf"))


@pytest.fixture(scope="module")
def sample_run():
    return ingest_folder(SAMPLE_DIR, known_projects())


def test_sample_has_39_pdfs():
    assert len(ALL_PDFS) == 39


@pytest.mark.parametrize("pdf", ALL_PDFS, ids=lambda p: p.name)
def test_every_page_has_text_and_its_footer_is_removed(pdf):
    doc = read_pdf(pdf)
    assert doc.page_count >= 1
    assert doc.pages_without_text == []
    for page in doc.pages:
        assert "SAMPLE DATA" not in page.text
        assert f"Page {page.number} of {doc.page_count}" not in page.text
        assert any(f"Page {page.number} of {doc.page_count}" in f for f in page.footer)


def test_schedule_of_values_that_spans_pages_is_one_table():
    doc = read_pdf(SAMPLE_DIR / N / "02_contracts" / "SC-2403-02_Ironclad-Steel.pdf")
    sov = [t for t in doc.tables if t.header[0] == "Item"]
    assert len(sov) == 1
    t = sov[0]
    assert t.pages == [2, 3]
    numbered = [r for r in t.rows if r.cells[0]]
    assert [r.cells[0] for r in numbered] == [f"{i:02d}" for i in range(1, 35)]
    # The header repeated on page 3 is not a data row.
    assert all(r.cells[0] != "Item" for r in t.rows)
    assert {r.page for r in numbered} == {2, 3}
    lines, total = line_table(doc, "subcontract")
    assert sum(lines) == total == Decimal("4460000.00")


@pytest.mark.parametrize("rel, lines, total", [
    (f"{N}/02_contracts/SC-2403-05_Northwind-Dock.pdf", 6, "836400.00"),         # work order, layout B
    (f"{N}/02_contracts/SC-2403-01_TerraFirm-Excavation.pdf", None, None),        # subcontract, layout A
])
def test_both_contract_layouts_give_their_line_table(rel, lines, total):
    res = read_and_classify(SAMPLE_DIR, SAMPLE_DIR / rel)
    got, printed = line_table(res.parsed, res.doc_type)
    assert got and sum(got) == printed
    if lines is not None:
        assert len(got) == lines and printed == Decimal(total)


def test_every_line_table_matches_the_manifest(sample_run):
    score = score_tables(sample_run, expected_from_manifest(manifest()))
    assert score.errors == []
    assert score.tables == 19 + 15
    assert score.cells == 172 + 35 + 34       # SOV lines, CO lines, one total each
    assert score.passed


def test_credit_amounts_in_parentheses_are_negative(sample_run):
    by_name = {r.rel_path.rsplit("/", 1)[-1]: r for r in sample_run}
    lines, total = line_table(by_name["CO-2401-003_Pending.pdf"].parsed, "change_order")
    assert total == Decimal("-47250.00")
    assert sum(lines) == total


def test_page_without_text_is_flagged_not_guessed(tmp_path):
    pdf = write_pdf(tmp_path / f"{N}/03_change-orders/CO-2403-009_Pending.pdf", [
        ["CHANGE ORDER", "Project No. PRJ-2403", "Change Order No. CO-2403-009",
         "Subcontract No. SC-2403-02"],
        [],   # a scanned page with no text layer
    ])
    assert read_pdf(pdf).pages_without_text == [2]
    res = read_and_classify(tmp_path, pdf)
    assert any("no text layer on page 2" in r for r in res.reasons)


def test_unreadable_file_is_quarantined(tmp_path):
    bad = tmp_path / N / "02_contracts" / "SC-2403-09_Broken.pdf"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"this is not a PDF")
    [res] = ingest_folder(tmp_path, known_projects())
    assert res.status == "quarantined"
    assert res.project_id is None


def _t(page, header, *rows):
    return Table(list(header), [Row(page, list(r)) for r in rows], [page])


def test_join_repeated_header():
    p1 = Page(1, "", [], 100, [_t(1, ("Item", "Amount"), ("01", "$1"), ("02", "$2"))])
    p2 = Page(2, "", [], 100, [_t(2, ("Item", "Amount"), ("03", "$3"), ("", "TOTAL $6"))])
    [t] = join_tables([p1, p2])
    assert [r.cells[0] for r in t.rows] == ["01", "02", "03", ""]
    assert t.pages == [1, 2]


def test_join_headerless_continuation():
    p1 = Page(1, "", [], 100, [_t(1, ("Item", "Amount"), ("01", "$1"))])
    # pdfplumber reads the first row of the continuation as its header.
    p2 = Page(2, "", [], 100, [_t(2, ("02", "$2"), ("", "TOTAL $3"))])
    [t] = join_tables([p1, p2])
    assert [r.cells[0] for r in t.rows] == ["01", "02", ""]


def test_no_join_after_a_total_or_with_other_columns():
    p1 = Page(1, "", [], 100, [_t(1, ("Item", "Amount"), ("01", "$1"), ("", "TOTAL $1"))])
    p2 = Page(2, "", [], 100, [_t(2, ("02", "$2"), ("03", "$3"))])
    assert len(join_tables([p1, p2])) == 2
    p3 = Page(2, "", [], 100, [_t(2, ("Line", "Qty", "Amount"), ("01", "1", "$1"))])
    assert len(join_tables([Page(1, "", [], 100, [_t(1, ("Item", "Amount"), ("01", "$1"))]), p3])) == 2
