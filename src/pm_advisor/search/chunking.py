"""Stage 9, first half: split a published document into cited chunks.

    chunks = chunk_document(parsed, doc_type, label)

The rules from the design:
  * split by section: articles, exhibits, numbered terms, a change order's
    description and approval block, a project summary's numbered sections;
  * chunks of roughly 300 to 800 tokens: short sections next to each other
    are packed together, a section longer than the cap is split at line
    breaks;
  * tables are kept whole, as chunks of their own (a schedule of values, a
    pricing schedule, a change order's cost breakdown, a budget table). A
    table longer than the cap is split by rows, each part with its header;
  * every chunk has its page range and section title, and a context line
    naming the document, project and vendor, because a clause rarely names
    them itself ("notice of any claim ... within 7 calendar days" says
    nothing about Granite Line or Harborview).

A section is a table when it holds the header row of a table stage 2
found, and that header reads like one: three or more columns of words. The
sample's label and value blocks (a change order's "Project No. PRJ-2401
Change Order No. CO-2401-003" line) are laid out as tables too, but their
first row holds IDs, so they stay text.

Every line of the page text ends up in exactly one chunk, in order; the
footer was removed in stage 2. Token counts are estimated (4 characters a
token), which is close enough to size chunks; the embedding service reports
the real count.

The heading patterns follow the sample's layouts, like the ID patterns in
ingest/ids.py. Change them here when the real library is known.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

CHUNKER_VERSION = "chunk/1"
MIN_TOKENS = 300            # pack short sections until a chunk has about this much
MAX_TOKENS = 800            # never more than this, except a single line that long
CHARS_PER_TOKEN = 4

# A line that starts a section, and the title to give it.
_ARTICLE = re.compile(r"^(ARTICLE\s+\d+)\s*[-–]\s*(.+)$")
_EXHIBIT = re.compile(r"^(EXHIBIT\s+[A-Z])\s*[-–]\s*(.+)$")
_NUMBERED_SECTION = re.compile(r"^(\d+)\.\s+([A-Z][A-Za-z ,&/-]{2,60})$")          # "4. Budget and Schedule"
_NUMBERED_TERM = re.compile(r"^(\d+)\.\s+([A-Z][A-Za-z ,&/-]{2,40})\.\s+\S")      # "3. Changes. Claims for ..."
_TABLE_CAPTION = re.compile(r"^(Table\s+\d+(?:\.\d+)*)\s*[-–]\s*(.+)$")
_NAMED_HEADINGS = {
    "description of change", "cost breakdown", "contract sum and time", "approval",
    "pricing schedule", "terms and conditions",
}
_SIGNATURES = re.compile(r"^(CONTRACTOR\s+SUBCONTRACTOR|Authorized for\s+.+)$")

PREAMBLE_TITLES = {
    "subcontract": "Agreement details",
    "work_order": "Work order details",
    "change_order": "Change order details",
    "project_summary": "Project summary header",
}


@dataclass
class Label:
    """What the chunk's context line says about its document. Built from
    the published rows, so it carries the names a question uses."""
    doc_number: str                  # SC-2401-01, CO-2401-003, PRJ-2401
    doc_type: str
    project_id: str
    project_name: str | None = None
    vendor_name: str | None = None
    contract_id: str | None = None   # a change order's contract

    _TYPE_WORDS = {"subcontract": "subcontract", "work_order": "work order",
                   "change_order": "change order", "project_summary": "project summary"}

    def context(self) -> str:
        what = f"{self.doc_number} {self._TYPE_WORDS.get(self.doc_type, self.doc_type)}"
        if self.doc_type == "change_order" and self.contract_id:
            what += f" on {self.contract_id}"
        parts = [what, " ".join(p for p in (self.project_id, self.project_name) if p)]
        if self.vendor_name:
            parts.append(self.vendor_name)
        return " | ".join(parts)


@dataclass
class Line:
    page: int
    text: str


@dataclass
class Section:
    title: str
    lines: list[Line] = field(default_factory=list)
    is_table: bool = False
    header_at: int | None = None     # index of a table's header row in lines

    @property
    def text(self) -> str:
        return "\n".join(ln.text for ln in self.lines)


@dataclass
class Chunk:
    chunk_no: int
    kind: str                        # 'text' or 'table'
    section_title: str
    page_start: int
    page_end: int
    text: str                        # the document's own words, for citing
    context: str                     # document, project and vendor

    @property
    def embed_text(self) -> str:
        """What gets embedded: the context line, the title and the text."""
        return f"{self.context}\n{self.section_title}\n{self.text}"

    @property
    def token_estimate(self) -> int:
        return estimate_tokens(self.embed_text)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.embed_text.encode()).hexdigest()


def estimate_tokens(text: str) -> int:
    return max(1, -(-len(text) // CHARS_PER_TOKEN))


def _heading(line: str) -> tuple[str, bool] | None:
    """(title, starts_with_body) when the line opens a section."""
    s = line.strip()
    for pat in (_ARTICLE, _EXHIBIT, _TABLE_CAPTION):
        m = pat.match(s)
        if m:
            return s, False
    m = _NUMBERED_SECTION.match(s)
    if m:
        return f"{m.group(1)}. {m.group(2).strip()}", False
    m = _NUMBERED_TERM.match(s)
    if m:
        return f"{m.group(1)}. {m.group(2).strip()}", True
    if s.lower() in _NAMED_HEADINGS:
        return s, False
    if _SIGNATURES.match(s):
        return "Signatures", True
    return None


def _table_header_lines(parsed) -> set[str]:
    """Header rows of the tables stage 2 found, as the text layer prints
    them. A section that holds one of these lines is a table. Two-column
    tables are left out: in the sample they are label and value blocks
    laid out as tables, not data."""
    out = set()
    for t in getattr(parsed, "tables", []) or []:
        if len(t.header) >= 3 and not any(re.search(r"\d", c) for c in t.header):
            out.add(_squash(" ".join(t.header)))
    return out


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def sections(parsed, doc_type: str) -> list[Section]:
    """The document's lines grouped into sections, in reading order."""
    headers = _table_header_lines(parsed)
    out = [Section(PREAMBLE_TITLES.get(doc_type, "Document details"))]
    for page in parsed.pages:
        for raw in page.text.splitlines():
            if not raw.strip():
                continue
            h = _heading(raw)
            if h is not None:
                out.append(Section(h[0]))
                if not h[1]:
                    out[-1].lines.append(Line(page.number, raw.strip()))
                    continue
            out[-1].lines.append(Line(page.number, raw.strip()))
            if _squash(raw) in headers and not out[-1].is_table:
                out[-1].is_table = True
                out[-1].header_at = len(out[-1].lines) - 1
    return [s for s in out if s.lines]


def _split_long(sec: Section, max_tokens: int) -> list[Section]:
    """A section over the cap, cut at line breaks. A table's parts repeat
    its title line and header, so each part reads as a table."""
    lead = sec.lines[:sec.header_at + 1] if sec.is_table and sec.header_at is not None else []
    body = sec.lines[len(lead):]
    parts, cur = [], []
    lead_tokens = estimate_tokens("\n".join(ln.text for ln in lead)) if lead else 0
    for ln in body:
        if cur and lead_tokens + estimate_tokens("\n".join(x.text for x in cur + [ln])) > max_tokens:
            parts.append(cur)
            cur = []
        cur.append(ln)
    if cur:
        parts.append(cur)
    if len(parts) <= 1:
        return [sec]
    out = []
    for i, p in enumerate(parts, start=1):
        repeat = [Line(p[0].page, ln.text) for ln in lead] if i > 1 else list(lead)
        out.append(Section(f"{sec.title} (part {i} of {len(parts)})", repeat + p, sec.is_table,
                           len(lead) - 1 if lead else None))
    return out


def chunk_document(parsed, doc_type: str, label: Label,
                   min_tokens: int = MIN_TOKENS, max_tokens: int = MAX_TOKENS) -> list[Chunk]:
    context = label.context()
    secs: list[Section] = []
    for s in sections(parsed, doc_type):
        secs.extend(_split_long(s, max_tokens) if estimate_tokens(s.text) > max_tokens else [s])

    groups: list[list[Section]] = []
    for s in secs:
        if s.is_table:
            groups.append([s])
            continue
        last = groups[-1] if groups else None
        if last and not last[0].is_table:
            size = estimate_tokens("\n".join(x.text for x in last))
            if size < min_tokens and size + estimate_tokens(s.text) <= max_tokens:
                last.append(s)
                continue
        groups.append([s])

    chunks = []
    for n, g in enumerate(groups, start=1):
        lines = [ln for s in g for ln in s.lines]
        chunks.append(Chunk(
            chunk_no=n,
            kind="table" if g[0].is_table else "text",
            section_title="; ".join(s.title for s in g),
            page_start=min(ln.page for ln in lines),
            page_end=max(ln.page for ln in lines),
            text="\n".join(ln.text for ln in lines),
            context=context))
    return chunks
