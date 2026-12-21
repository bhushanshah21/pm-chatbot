"""Find a document's line table in the text layer and read its amounts.

Stage 5 (table parse) in the design: the schedule of values, pricing
schedule, change order cost breakdown and project budget, read straight from
the PDF's table structure with no model involved. Step 2 scores these against
the manifest; step 3 uses them as an independent second reading of the lines
the model extracts, and a disagreement sends the document to review.
"""

from __future__ import annotations

from decimal import Decimal

from pm_advisor.ingest.normalize import parse_amount_or_zero, parse_money

# First header cell of the line table in each document type.
LINE_TABLE_HEADERS = {"subcontract": "item", "work_order": "line", "change_order": "no."}
AMOUNT_HEADERS = ("scheduled value", "extended", "amount")


def numbered_table(parsed, first_header: str, amount_headers, zero_dash: bool = False):
    """(amounts of the numbered rows, printed total, pages) of the first table
    whose first header cell is first_header, or (None, None, None)."""
    parse = parse_amount_or_zero if zero_dash else parse_money
    for t in parsed.tables:
        if not t.header or t.header[0].lower() != first_header:
            continue
        col = next((i for i, h in enumerate(t.header) if h.lower() in amount_headers), None)
        if col is None:
            continue
        lines: list[Decimal | None] = []
        total = None
        for row in t.rows:
            cells = row.cells
            if cells[0].strip():
                lines.append(parse(cells[col]) if col < len(cells) else None)
            elif any("total" in c.lower() for c in cells):
                total = parse(cells[col]) if col < len(cells) else None
        return lines, total, list(t.pages)
    return None, None, None


def line_table(parsed, doc_type: str):
    """The schedule of values, pricing schedule or CO cost breakdown, as
    (amounts of the numbered lines, printed total)."""
    key = LINE_TABLE_HEADERS.get(doc_type)
    if key is None:
        return None, None
    lines, total, _ = numbered_table(parsed, key, AMOUNT_HEADERS)
    return lines, total


def budget_table(parsed):
    """A project summary's budget by cost code, as (budget amounts, printed total)."""
    lines, total, _ = numbered_table(parsed, "cost code", ("budget",), zero_dash=True)
    return lines, total
