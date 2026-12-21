"""Stage 2, text and layout: read a PDF's text layer page by page.

What comes out, per document:
  * each page's text with the repeated footer removed, its page number, its
    character count and whether it has too little text to trust;
  * the tables on each page (pdfplumber's ruling-free table finder), and
    logical tables where a table that continues onto the next page is joined
    back into one and its repeated header dropped.

No OCR: the library is born-digital, so a page with almost no text is a
problem to look at, not something to guess at. The document goes to review.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pdfplumber

STAGE = "text_layout"
STAGE_VERSION = "text_layout/1"

# A page with fewer characters than this has no usable text layer.
MIN_PAGE_CHARS = 20

# Footer lines: "... | Page 2 of 3" and the sample set's "SAMPLE DATA" notice.
FOOTER_PATTERNS = (
    re.compile(r"\bPage\s+\d+\s+of\s+\d+\s*$", re.I),
    re.compile(r"^\s*SAMPLE DATA\b"),
)


@dataclass
class Row:
    page: int
    cells: list[str]


@dataclass
class Table:
    """One table, possibly joined from several pages."""
    header: list[str]
    rows: list[Row]
    pages: list[int]

    def column(self, name: str) -> int | None:
        for i, h in enumerate(self.header):
            if h.lower() == name.lower():
                return i
        return None


@dataclass
class Page:
    number: int
    text: str
    footer: list[str]
    chars: int
    tables: list[Table] = field(default_factory=list)

    @property
    def has_text(self) -> bool:
        return self.chars >= MIN_PAGE_CHARS


@dataclass
class ParsedDocument:
    path: Path
    sha256: str
    size_bytes: int
    pages: list[Page]
    tables: list[Table]          # logical tables, joined across pages

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def pages_without_text(self) -> list[int]:
        return [p.number for p in self.pages if not p.has_text]

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in self.pages)

    def to_json(self) -> dict:
        """What the stage records in ingest_runs.output."""
        return {
            "page_count": self.page_count,
            "pages_without_text": self.pages_without_text,
            "pages": [{"page": p.number, "chars": p.chars, "footer": p.footer, "text": p.text}
                      for p in self.pages],
            "tables": [{"pages": t.pages, "header": t.header,
                        "rows": [asdict(r) for r in t.rows]} for t in self.tables],
        }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def _clean(cell) -> str:
    return re.sub(r"\s+", " ", cell or "").strip()


def _is_footer(line: str) -> bool:
    return any(p.search(line) for p in FOOTER_PATTERNS)


def _split_footer(text: str) -> tuple[str, list[str]]:
    lines = text.splitlines()
    footer = [ln.strip() for ln in lines if _is_footer(ln)]
    body = [ln for ln in lines if not _is_footer(ln)]
    return "\n".join(body).strip(), footer


def _page_tables(page, page_no: int) -> list[Table]:
    out = []
    for raw in page.extract_tables():
        rows = [[_clean(c) for c in r] for r in raw if r and any(_clean(c) for c in r)]
        # A footer caught in a table is not data.
        rows = [r for r in rows if not any(_is_footer(c) for c in r)]
        if len(rows) < 2:
            continue
        out.append(Table(header=rows[0], rows=[Row(page_no, r) for r in rows[1:]], pages=[page_no]))
    return out


def _norm_header(cells: list[str]) -> tuple[str, ...]:
    return tuple(c.lower() for c in cells)


def _looks_like_header(cells: list[str]) -> bool:
    """Header rows are words; data rows hold an amount or a line number."""
    return not any(re.search(r"\d", c) for c in cells)


def _ends_table(table: Table) -> bool:
    last = " ".join(table.rows[-1].cells).lower() if table.rows else ""
    return "total" in last


def join_tables(pages: list[Page]) -> list[Table]:
    """Join a table that runs onto the next page into one logical table.

    The continuation is the first table on the next page. It joins when it
    repeats the header (the header is dropped), or when it has the same
    number of columns, no header of its own, and the table above has not
    reached its total line yet.
    """
    logical: list[Table] = []
    prev_page_last: Table | None = None
    for page in pages:
        for i, t in enumerate(page.tables):
            cont = None
            if i == 0 and prev_page_last is not None:
                if _norm_header(t.header) == _norm_header(prev_page_last.header):
                    cont = t.rows
                elif (len(t.header) == len(prev_page_last.header)
                      and not _looks_like_header(t.header)
                      and not _ends_table(prev_page_last)):
                    cont = [Row(page.number, t.header)] + t.rows
            if cont is not None:
                prev_page_last.rows.extend(cont)
                prev_page_last.pages.append(page.number)
                t_logical = prev_page_last
            else:
                t_logical = Table(header=list(t.header), rows=list(t.rows), pages=list(t.pages))
                logical.append(t_logical)
            if i == len(page.tables) - 1:
                prev_page_last = t_logical
        if not page.tables:
            prev_page_last = None
    return logical


def read_pdf(path: Path) -> ParsedDocument:
    path = Path(path)
    pages: list[Page] = []
    with pdfplumber.open(path) as pdf:
        for n, p in enumerate(pdf.pages, start=1):
            body, footer = _split_footer(p.extract_text() or "")
            chars = len(re.sub(r"\s", "", body))
            pages.append(Page(number=n, text=body, footer=footer, chars=chars,
                              tables=_page_tables(p, n)))
    return ParsedDocument(path=path, sha256=sha256_file(path), size_bytes=path.stat().st_size,
                          pages=pages, tables=join_tables(pages))
