"""Citations for one conversation.

Every figure a tool returns comes with the page it is printed on (from
api.field_provenance, written when the document was published) or, for
contract wording, the pages of the search result. The registry gives each
distinct (document, page) a short id, S1, S2, ..., that the model writes
after the figure, and remembers which figures each source can back:

  * a printed field: the stored value and its quoted line;
  * a computed figure (a contract's current value is its original value plus
    the approved change orders): the computed value is registered with every
    source it was computed from, so citing any of them is accepted, and the
    answer lists them all;
  * a search result: every figure printed in the passage.

verify.py checks answers against this registry, and the rendered answer
turns each [S#] into a numbered footnote with the file name and page.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pm_advisor.chat.figures import Figure, figures_in, figures_of_value


@dataclass
class Source:
    sid: str
    document_id: str
    doc_number: str          # PRJ-2401, SC-2401-01 or CO-2401-003
    file_name: str
    source_uri: str
    project_id: str
    page_start: int
    page_end: int
    quotes: list[str] = field(default_factory=list)
    figures: set[Figure] = field(default_factory=set)

    @property
    def pages(self) -> str:
        if self.page_start == self.page_end:
            return f"page {self.page_start}"
        return f"pages {self.page_start}-{self.page_end}"

    def to_json(self) -> dict:
        return {"id": self.sid, "document_id": self.document_id, "document": self.doc_number,
                "file": self.file_name, "source_uri": self.source_uri, "project_id": self.project_id,
                "page_start": self.page_start, "page_end": self.page_end,
                "quotes": self.quotes[:3]}


@dataclass
class DocInfo:
    document_id: str
    doc_number: str
    source_uri: str
    project_id: str

    @property
    def file_name(self) -> str:
        return self.source_uri.rsplit("/", 1)[-1]


class SourceRegistry:
    def __init__(self):
        self._by_key: dict[tuple[str, int, int], Source] = {}
        self.by_id: dict[str, Source] = {}

    def add(self, doc: DocInfo, page_start: int | None, page_end: int | None = None,
            quote: str | None = None, value=None, text: str | None = None) -> Source:
        p1 = int(page_start or 1)
        p2 = int(page_end or p1)
        key = (doc.document_id, p1, p2)
        src = self._by_key.get(key)
        if src is None:
            src = Source(f"S{len(self.by_id) + 1}", doc.document_id, doc.doc_number, doc.file_name,
                         doc.source_uri, doc.project_id, p1, p2)
            self._by_key[key] = src
            self.by_id[src.sid] = src
        if quote and quote not in src.quotes:
            src.quotes.append(quote)
            src.figures |= figures_in(quote)
        if text:
            src.figures |= figures_in(text)
        src.figures |= figures_of_value(value)
        return src

    def back(self, sources: list[Source], value) -> None:
        """A computed value: each of its input sources may back it."""
        figs = figures_of_value(value)
        for s in sources:
            s.figures |= figs

    def __len__(self) -> int:
        return len(self.by_id)

    def all(self) -> list[Source]:
        return list(self.by_id.values())

    def projects(self) -> set[str]:
        return {s.project_id for s in self.by_id.values()}
