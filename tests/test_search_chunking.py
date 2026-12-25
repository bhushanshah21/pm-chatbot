"""Stage 9 chunking on the 39 sample PDFs. No database needed."""

import re
from pathlib import Path

import pytest

from pm_advisor.ingest.textlayer import read_pdf
from pm_advisor.search.chunking import (
    MAX_TOKENS, Chunk, Label, chunk_document, estimate_tokens, sections,
)

from .ingest_helpers import SAMPLE_DIR

PDFS = sorted(SAMPLE_DIR.rglob("*.pdf"))


def doc_type_of(path: Path) -> str:
    stem = path.stem
    if stem.startswith("CO-"):
        return "change_order"
    if stem.startswith("PRJ-"):
        return "project_summary"
    return "work_order" if stem in {"SC-2403-05_Northwind-Dock", "SC-2404-03_Clearview-Glazing",
                                    "SC-2405-01_Delta-Process"} else "subcontract"


_PARSED = {}


def parsed(path: Path):
    if path not in _PARSED:
        _PARSED[path] = read_pdf(path)
    return _PARSED[path]


def chunks_of(path: Path) -> list[Chunk]:
    number = path.stem.split("_")[0]
    return chunk_document(parsed(path), doc_type_of(path), Label(number, doc_type_of(path), "PRJ-0000"))


@pytest.mark.parametrize("path", PDFS, ids=lambda p: p.stem)
def test_every_line_lands_in_one_chunk_in_order(path):
    lines = [ln.strip() for p in parsed(path).pages for ln in p.text.splitlines() if ln.strip()]
    chunked = [ln for c in chunks_of(path) for ln in c.text.split("\n")]
    assert chunked == lines


@pytest.mark.parametrize("path", PDFS, ids=lambda p: p.stem)
def test_chunks_are_sized_paged_and_titled(path):
    cs = chunks_of(path)
    assert [c.chunk_no for c in cs] == list(range(1, len(cs) + 1))
    for c in cs:
        assert estimate_tokens(c.text) <= MAX_TOKENS
        assert c.section_title and 1 <= c.page_start <= c.page_end <= len(parsed(path).pages)
        assert "SAMPLE DATA" not in c.text and not re.search(r"Page \d+ of \d+", c.text)
    pages = {ln_page for c in cs for ln_page in range(c.page_start, c.page_end + 1)}
    assert pages == set(range(1, len(parsed(path).pages) + 1))


def test_subcontract_articles_and_the_schedule_of_values():
    path = SAMPLE_DIR / "PRJ-2401_Harborview-Medical-Office/02_contracts/SC-2401-01_TerraFirm-Excavation.pdf"
    cs = chunks_of(path)
    titles = [s.title for s in sections(parsed(path), "subcontract")]
    assert titles[:3] == ["Agreement details", "ARTICLE 1 - THE WORK", "ARTICLE 2 - SUBCONTRACT SUM"]
    assert "ARTICLE 5 - CHANGES IN THE WORK" in titles and "Signatures" in titles
    # The schedule of values is one table chunk, whole, with its total line.
    tables = [c for c in cs if c.kind == "table"]
    assert len(tables) == 1 and tables[0].section_title.startswith("EXHIBIT A - SCHEDULE OF VALUES")
    assert "01 Mobilization and bonds" in tables[0].text and "TOTAL SUBCONTRACT SUM $1,245,000.00" in tables[0].text
    # The notice clause is in exactly one chunk, and that chunk names the article.
    notice = [c for c in cs if "within 7 calendar days" in " ".join(c.text.split())]
    assert len(notice) == 1 and "ARTICLE 5 - CHANGES IN THE WORK" in notice[0].section_title


def test_table_across_pages_stays_one_chunk():
    # SC-2403-02's 34-line schedule of values runs over pages 2 and 3.
    path = SAMPLE_DIR / "PRJ-2403_Northgate-Logistics-Warehouse/02_contracts/SC-2403-02_Ironclad-Steel.pdf"
    sov = [c for c in chunks_of(path) if c.kind == "table"]
    assert len(sov) == 1 and (sov[0].page_start, sov[0].page_end) == (2, 3)
    assert sum(1 for ln in sov[0].text.split("\n") if re.match(r"^\d{2} ", ln)) == 34


def test_change_order_sections():
    path = SAMPLE_DIR / "PRJ-2401_Harborview-Medical-Office/03_change-orders/CO-2401-003_Pending.pdf"
    cs = chunks_of(path)
    titles = [s.title for s in sections(parsed(path), "change_order")]
    assert titles == ["Change order details", "Description of Change", "Cost Breakdown",
                      "Contract Sum and Time", "Approval"]
    # The header block (its first row holds IDs) is text, packed with the
    # short description; the cost breakdown is a table of its own.
    assert cs[0].kind == "text" and cs[0].section_title == "Change order details; Description of Change"
    assert "VRF" in cs[0].text
    cost = [c for c in cs if c.kind == "table"]
    assert [c.section_title for c in cost] == ["Cost Breakdown"]
    assert "Total this Change Order ($47,250.00)" in cost[0].text
    assert "PENDING" in cs[-1].text and "Approval" in cs[-1].section_title


def test_work_order_terms_are_sections():
    path = SAMPLE_DIR / "PRJ-2403_Northgate-Logistics-Warehouse/02_contracts/SC-2403-05_Northwind-Dock.pdf"
    titles = [s.title for s in sections(parsed(path), "work_order")]
    assert titles == ["Work order details", "Pricing Schedule", "Terms and Conditions", "1. Payment",
                      "2. Schedule", "3. Changes", "4. Warranty", "5. General conditions", "Signatures"]
    pricing = [c for c in chunks_of(path) if c.kind == "table"]
    assert len(pricing) == 1 and "Total order value $836,400.00" in pricing[0].text


def test_long_sections_are_split_and_tables_keep_their_header():
    path = SAMPLE_DIR / "PRJ-2403_Northgate-Logistics-Warehouse/02_contracts/SC-2403-02_Ironclad-Steel.pdf"
    cs = chunk_document(parsed(path), "subcontract", Label("SC-2403-02", "subcontract", "PRJ-2403"),
                        min_tokens=50, max_tokens=150)
    sov = [c for c in cs if c.kind == "table"]
    assert len(sov) > 1
    header = "Item Description of work Scheduled value % of total"
    assert all(header in c.text for c in sov)
    assert all("(part " in c.section_title for c in sov)
    assert all(estimate_tokens(c.text) <= 150 for c in cs)


def test_context_line_names_document_project_and_vendor():
    label = Label("CO-2401-003", "change_order", "PRJ-2401", "Harborview Medical Office Building",
                  "Evergreen Mechanical Services", contract_id="SC-2401-04")
    assert label.context() == ("CO-2401-003 change order on SC-2401-04 | PRJ-2401 Harborview Medical Office "
                               "Building | Evergreen Mechanical Services")
    path = SAMPLE_DIR / "PRJ-2401_Harborview-Medical-Office/03_change-orders/CO-2401-003_Pending.pdf"
    c = chunk_document(parsed(path), "change_order", label)[0]
    assert c.embed_text.startswith(label.context() + "\n" + c.section_title + "\n")


def test_chunking_is_deterministic():
    path = PDFS[0]
    assert [c.content_hash for c in chunks_of(path)] == [c.content_hash for c in chunks_of(path)]
