"""The number and citation check, and figure matching (no database)."""

from pm_advisor.chat.figures import figures_in
from pm_advisor.chat.sources import DocInfo, SourceRegistry
from pm_advisor.chat.verify import check_answer, cites_in, render

SC = DocInfo("d1", "SC-2401-01", "PRJ-2401_x/02_contracts/SC-2401-01_TerraFirm.pdf", "PRJ-2401")
CO = DocInfo("d2", "CO-2401-001", "PRJ-2401_x/03_change-orders/CO-2401-001_Approved.pdf", "PRJ-2401")


def registry():
    reg = SourceRegistry()
    s1 = reg.add(SC, 1, quote="the sum of One Million Two Hundred Forty-Five Thousand Dollars ($1,245,000.00)")
    s2 = reg.add(CO, 1, quote="New Subcontract Sum including this Change Order $1,400,325.00")
    reg.add(SC, 2, text="Subcontractor shall give written notice of any claim within 7 calendar days. "
                        "Retainage of 10% shall be withheld. Complete by July 25, 2025.")
    reg.back([s1, s2], 1400325)
    return reg


def test_figures_match_across_formats():
    assert figures_in("$1,400,325") == figures_in("$1,400,325.00") == {("money", "1400325.00")}
    assert figures_in("($47,250.00)") == figures_in("-$47,250.00") == figures_in("a credit of $47,250.00")
    assert figures_in("04/18/2025") == figures_in("April 18, 2025") == figures_in("Apr 18, 2025") \
        == figures_in("2025-04-18") == {("date", "2025-04-18")}
    assert figures_in("10%") == figures_in("10 percent") == {("percent", "10")}
    assert figures_in("within 7 calendar days") == figures_in("7 days") == figures_in("a 7-day notice") \
        == {("days", "7")}
    # Counts, years and document numbers are not figures.
    assert figures_in("3 change orders on SC-2401-01 and CO-2401-003 in 2025, PRJ-2401") == set()


def test_cited_figures_pass():
    c = check_answer("The current value is $1,400,325.00 [S2]. It started at $1,245,000.00 [S1].", registry())
    assert c.ok, c.problems
    assert c.figures == 2 and c.cited == ["S2", "S1"]


def test_computed_figure_may_cite_any_of_its_inputs():
    assert check_answer("Current value: $1,400,325.00 [S1].", registry()).ok


def test_figure_without_citation_fails():
    c = check_answer("The current value is $1,400,325.00.", registry())
    assert not c.ok and "no citation" in c.problems[0]


def test_figure_not_in_cited_source_fails():
    c = check_answer("The current value is $1,450,000.00 [S2].", registry())
    assert not c.ok and "not in the cited source" in c.problems[0]
    # Right number, wrong source.
    assert not check_answer("Retainage is 10% [S2].", registry()).ok


def test_unknown_source_fails():
    c = check_answer("Retainage is 10% [S9].", registry())
    assert not c.ok and any("S9" in p for p in c.problems)


def test_wording_figures_come_from_the_passage():
    reg = registry()
    assert check_answer("Notice is due within 7 calendar days [S3], and 10% is held back [S3].", reg).ok
    assert not check_answer("Notice is due within 10 calendar days [S3].", reg).ok


def test_question_figures_are_exempt():
    reg = registry()
    text = "On April 1, 2025 the contract was worth $1,245,000.00 [S1]."
    assert not check_answer(text, reg).ok
    assert check_answer(text, reg, exempt=figures_in("What was it worth on April 1, 2025?")).ok


def test_list_lines_share_their_citation():
    text = "Pending:\n- CO-2401-003: -$47,250.00, issued 02/12/2026 [S1]"
    reg = SourceRegistry()
    reg.add(CO, 1, quote="($47,250.00) Date issued 02/12/2026")
    assert check_answer(text, reg).ok


def test_render_numbers_sources_in_order():
    text = "Value $1,400,325.00 [S2, S1]. Original $1,245,000.00 [S1]."
    assert cites_in(text) == ["S2", "S1"]
    assert render(text, ["S2", "S1"]) == "Value $1,400,325.00 [1, 2]. Original $1,245,000.00 [2]."
