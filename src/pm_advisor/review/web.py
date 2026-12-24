"""The review screen: a small WSGI app, server-rendered HTML, no JavaScript.

    app = ReviewApp(service, identify=header_identity(), pdfs=LocalPdfStore(root))

Pages:
  GET  /                         the queue: every document waiting, why, and for how long
  GET  /doc/<id>                 one document: failed checks, the fields beside the source page
  POST /doc/<id>/save            save corrections and re-run the checks
  POST /doc/<id>/approve         approve; publishes when every check passes (and a second
                                 reviewer has approved, when a large amount was corrected)
  POST /doc/<id>/reject          reject with a reason
  POST /doc/<id>/reassign        set the project, contract and change order
  GET  /doc/<id>/page/<n>.png    the PDF page, with the selected value boxed

Who the user is comes from identify(environ): behind Azure Container Apps
authentication (Entra ID) that is the X-MS-CLIENT-PRINCIPAL-NAME header the
platform sets; locally a fixed dev user. Whether they may use the screen is
the service's question to the role source, on every request.

Document text is untrusted: everything shown is HTML-escaped, the page
allows no scripts (Content-Security-Policy), and every form carries a token
tied to the user, so another site can't post on a reviewer's behalf.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import io
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, quote

from pm_advisor.extract.schemas import FIELDS, TABLES
from pm_advisor.review import corrections as corr
from pm_advisor.review.roles import PM_CONTROLS_MANAGER
from pm_advisor.review.service import Conflict, Forbidden, NotFound, ReviewError, ReviewService, ReviewView

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROUTE_DOC = re.compile(rf"^/doc/({UUID})$")
ROUTE_POST = re.compile(rf"^/doc/({UUID})/(save|approve|reject|reassign)$")
ROUTE_PAGE = re.compile(rf"^/doc/({UUID})/page/([1-9][0-9]{{0,3}})\.png$")
MAX_BODY = 1_000_000
TURNAROUND_BUSINESS_DAYS = 2
TYPE_LABEL = {"subcontract": "Subcontract", "work_order": "Work order", "change_order": "Change order",
              "project_summary": "Project summary", "other": "Other", None: "Unknown type"}
STAGE_LABEL = {"match": "Matching", "validate": "Checks", "field_extract": "Reading figures",
               "text_layout": "Reading text", None: ""}
HEADERS = [
    ("Content-Security-Policy", "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
    ("X-Frame-Options", "DENY"),
]
CSS = (Path(__file__).with_name("review.css")).read_text()


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def header_identity(header: str = "X-MS-CLIENT-PRINCIPAL-NAME"):
    """The signed-in user from a header that the platform's authentication
    sets and strips from incoming requests (Azure Container Apps built-in
    auth). Only safe behind that platform."""
    key = "HTTP_" + header.upper().replace("-", "_")
    return lambda environ: (environ.get(key) or "").strip() or None


def fixed_identity(user: str):
    """Local development and tests: everyone is this user."""
    return lambda environ: user


def business_days_since(since, today: dt.date | None = None) -> int | None:
    if since is None:
        return None
    start = since.date() if isinstance(since, dt.datetime) else since
    today = today or dt.date.today()
    days, d = 0, start
    while d < today:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            days += 1
    return days


# -- PDF pages ----------------------------------------------------------------------

class LocalPdfStore:
    """PDFs under a folder laid out like the library (the sample folder now;
    Blob Storage once SharePoint sync lands in step 8). A file is served only
    if it is inside the folder and its SHA-256 is the document's."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._hashes: dict[tuple[str, float], str] = {}

    def path_for(self, source_uri: str, sha256: str) -> Path | None:
        try:
            path = (self.root / source_uri).resolve()
            path.relative_to(self.root)
        except (ValueError, OSError):
            return None
        if not path.is_file():
            return None
        key = (str(path), path.stat().st_mtime)
        if key not in self._hashes:
            self._hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        return path if self._hashes[key] == sha256 else None

    @staticmethod
    def render(path: Path, page_no: int, terms: list[str]) -> bytes | None:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            if not 1 <= page_no <= len(pdf.pages):
                return None
            page = pdf.pages[page_no - 1]
            image = page.to_image(resolution=110)
            for term in terms:
                hits = page.search(term, regex=False) if term else []
                if hits:
                    image.draw_rects(hits, stroke=(214, 40, 40), stroke_width=3, fill=(255, 214, 0, 70))
                    break
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            return buf.getvalue()


# -- the app ---------------------------------------------------------------------------

class ReviewApp:
    def __init__(self, service: ReviewService, identify, pdfs: LocalPdfStore | None = None,
                 secret: bytes | None = None):
        self.service, self.identify, self.pdfs = service, identify, pdfs
        self.secret = secret or secrets.token_bytes(32)

    # -- plumbing ---------------------------------------------------------------
    def csrf(self, user: str) -> str:
        return hmac.new(self.secret, user.encode(), hashlib.sha256).hexdigest()

    def __call__(self, environ, start_response):
        status, headers, body = self.handle(environ)
        start_response(status, headers + HEADERS + [("Content-Length", str(len(body)))])
        return [body]

    def handle(self, environ) -> tuple[str, list, bytes]:
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO") or "/"
        if path == "/static/review.css" and method == "GET":
            return "200 OK", [("Content-Type", "text/css; charset=utf-8")], CSS.encode()
        user = self.identify(environ)
        if not user:
            return self._page("401 Unauthorized", "Sign in", "<p>Sign in to use the review queue.</p>", None)
        try:
            self.service.require(user)
        except Forbidden as exc:
            return self._page("403 Forbidden", "Not allowed", f"<p>{esc(exc)}</p>", user)
        query = parse_qs(environ.get("QUERY_STRING") or "")
        try:
            if method == "GET" and path == "/":
                return self._queue(user)
            if method == "GET" and (m := ROUTE_DOC.match(path)):
                return self._doc(user, m[1], query)
            if method == "GET" and (m := ROUTE_PAGE.match(path)):
                return self._image(user, m[1], int(m[2]), query)
            if method == "POST" and (m := ROUTE_POST.match(path)):
                return self._post(environ, user, m[1], m[2])
        except NotFound as exc:
            return self._page("404 Not Found", "Not found", f"<p>{esc(exc)}</p>", user)
        if method not in ("GET", "POST"):
            return "405 Method Not Allowed", [("Content-Type", "text/plain")], b"method not allowed"
        return self._page("404 Not Found", "Not found", "<p>No such page.</p>", user)

    def _page(self, status: str, title: str, body: str, user: str | None):
        who = (f'<span class="who">{esc(user)} · {esc(PM_CONTROLS_MANAGER)}</span>' if user else "")
        doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
               f'<meta name="viewport" content="width=device-width, initial-scale=1">'
               f'<title>{esc(title)} · PM Advisor review</title><link rel="stylesheet" href="/static/review.css">'
               f'</head><body><header class="top"><a class="brand" href="/">PM Advisor · Review queue</a>{who}'
               f'</header><main>{body}</main></body></html>')
        return status, [("Content-Type", "text/html; charset=utf-8")], doc.encode()

    # -- queue -------------------------------------------------------------------
    def _queue(self, user: str):
        items = self.service.queue(user)
        rows = []
        for q in items:
            age = business_days_since(q.in_review_since)
            late = age is not None and age > TURNAROUND_BUSINESS_DAYS
            since = q.in_review_since.strftime("%b %d, %Y") if hasattr(q.in_review_since, "strftime") else ""
            reason = q.reasons[0] if q.reasons else ("waiting for its contract" if q.status == "pending_link" else "")
            more = f' <span class="muted">+{len(q.reasons) - 1} more</span>' if len(q.reasons) > 1 else ""
            progress = []
            if q.corrections:
                progress.append(f"{q.corrections} correction{'s' if q.corrections > 1 else ''}")
            if q.approvals:
                progress.append(f"{q.approvals} approval{'s' if q.approvals > 1 else ''}")
            rows.append(
                f'<tr class="{"late" if late else ""}"><td><a href="/doc/{esc(q.document_id)}">'
                f'{esc(Path(q.source_uri).name)}</a><div class="muted small">{esc(Path(q.source_uri).parent)}</div></td>'
                f'<td>{esc(TYPE_LABEL.get(q.doc_type, q.doc_type))}</td>'
                f'<td>{esc(q.project_id or "none yet")}</td>'
                f'<td><span class="stage">{esc(STAGE_LABEL.get(q.review_stage, q.review_stage))}</span> '
                f'{esc(_short(reason, 160))}{more}</td>'
                f'<td>{esc(since)}{"<div class=late-flag>over 2 business days</div>" if late else ""}</td>'
                f'<td>{esc(", ".join(progress)) or "<span class=muted>not started</span>"}</td></tr>')
        n = len(items)
        body = [f"<h1>Review queue</h1><p class=lead>{n} document{'s' if n != 1 else ''} waiting. "
                "Nothing here is visible to the chatbot until it's published. "
                f"The turnaround is {TURNAROUND_BUSINESS_DAYS} business days.</p>"]
        if rows:
            body.append('<table class="queue"><thead><tr><th>Document</th><th>Type</th><th>Project</th>'
                        '<th>Why it\'s here</th><th>Waiting since</th><th>Progress</th></tr></thead><tbody>'
                        + "".join(rows) + "</tbody></table>")
        else:
            body.append("<p class=empty>The queue is empty.</p>")
        return self._page("200 OK", "Review queue", "".join(body), user)

    # -- one document --------------------------------------------------------------------
    def _doc(self, user, document_id, query, message: str = "", error: str = "", status: str = "200 OK"):
        view = self.service.view(user, document_id)
        return self._page(status, Path(view.state.source_uri).name,
                          self._doc_html(user, view, query, message, error), user)

    def _doc_html(self, user: str, v: ReviewView, query, message: str, error: str) -> str:
        s = v.state
        name = Path(s.source_uri).name
        age = business_days_since(s.in_review_since)
        meta = [TYPE_LABEL.get(s.doc_type, s.doc_type), s.project_id or "no project yet", s.contract_id, s.co_id,
                s.status.replace("_", " ")]
        out = [f'<p><a href="/">&larr; Back to the queue</a></p><h1>{esc(name)}</h1>'
               f'<p class="meta">{" · ".join(esc(m) for m in meta if m)}'
               f'<span class="muted"> · {esc(s.source_uri)}</span></p>']
        if age is not None and s.status in ("in_review", "pending_link"):
            late = age > TURNAROUND_BUSINESS_DAYS
            out.append(f'<p class="{"late-flag" if late else "muted"}">Waiting {age} business '
                       f'day{"s" if age != 1 else ""}{" (over the 2-day turnaround)" if late else ""}.</p>')
        if message:
            out.append(f'<div class="note ok">{esc(message)}</div>')
        if error:
            out.append(f'<div class="note err">{esc(error)}</div>')
        out.append(self._checks_html(v))

        field, page = self._focus(v, query)
        out.append('<div class="cols">')
        out.append(self._fields_html(user, v, field))
        out.append(self._source_html(v, field, page))
        out.append("</div>")
        if v.is_open:
            out.append(self._decide_html(user, v))
            out.append(self._match_html(user, v))
        out.append(self._history_html(v))
        return "".join(out)

    def _checks_html(self, v: ReviewView) -> str:
        s = v.state
        if v.result is not None and v.result.report is not None:
            rep = v.result.report
            failed = rep.failed
            head = (f"All {len(rep.checks)} checks pass on the corrected figures." if not failed else
                    f"{len(failed)} of {len(rep.checks)} checks fail.")
            items = "".join(f"<li><strong>{esc(c.name)}</strong>{': ' + esc(c.detail) if c.detail else ''}</li>"
                            for c in failed)
            passed = "".join(f"<li>{esc(c.name)}</li>" for c in rep.checks if c.ok)
            return (f'<section class="checks {"bad" if failed else "good"}"><h2>{esc(head)}</h2>'
                    f'{"<ul class=failed>" + items + "</ul>" if items else ""}'
                    f'<details><summary>Checks that pass ({len(rep.checks) - len(failed)})</summary>'
                    f'<ul class="passed">{passed}</ul></details></section>')
        reasons = "".join(f"<li>{esc(r)}</li>" for r in s.reasons) or "<li>No reason was recorded.</li>"
        stage = STAGE_LABEL.get(s.review_stage, s.review_stage) or "Review"
        extra = f"<p class=muted>{esc(v.build_error)}</p>" if v.build_error else ""
        return (f'<section class="checks bad"><h2>Why it stopped: {esc(stage.lower())}</h2>'
                f'<ul class="failed">{reasons}</ul>{extra}</section>')

    def _focus(self, v: ReviewView, query) -> tuple[str | None, int]:
        out = v.output or {}
        names = corr.field_names(v.state.doc_type) if v.state.doc_type in FIELDS else []
        field = (query.get("field") or [None])[0]
        if field not in names:
            field = next((n for n in names if n in v.flagged and (out.get(n) or {}).get("page")), None)
        page = 1
        if field and (out.get(field) or {}).get("page"):
            page = int(out[field]["page"])
        try:
            page = int((query.get("page") or [page])[0])
        except ValueError:
            pass
        count = len(v.state.parsed.pages) if v.state.parsed else 1
        return field, min(max(page, 1), max(count, 1))

    def _fields_html(self, user: str, v: ReviewView, focus: str | None) -> str:
        s = v.state
        if v.output is None:
            return ('<section class="fields"><h2>Figures</h2><p class="muted">Its figures haven\'t been read '
                    'yet. Once it has a project (below) the pipeline reads it and runs the checks.</p></section>')
        editable = v.is_open
        dis = "" if editable else " disabled"
        rows = []
        for spec in FIELDS[s.doc_type]:
            f = v.output.get(spec.name) or {}
            corrected = s.corrections.get(spec.name)
            cls = " ".join(c for c in ("flag" if spec.name in v.flagged else "",
                                       "focus" if spec.name == focus else "") if c)
            badge = ""
            if corrected is not None:
                mv = corrected.model_value if isinstance(corrected.model_value, dict) else {}
                badge = (f'<div class="badge">corrected by {esc(corrected.corrected_by)}; model read '
                         f'"{esc(mv.get("value", ""))}"</div>')
            label = spec.name.replace("_", " ")
            req = ' <span class="req" title="required">*</span>' if spec.required else ""
            show = (f'<a class="show" href="/doc/{esc(s.document_id)}?field={esc(spec.name)}#source">show</a>'
                    if f.get("page") else "")
            rows.append(
                f'<tr class="{cls}"><th scope="row">{esc(label)}{req}{badge}</th>'
                f'<td><input name="f:{esc(spec.name)}:value" value="{esc(f.get("value", ""))}"'
                f' aria-label="{esc(label)} value"{dis}></td>'
                f'<td><input class="num" name="f:{esc(spec.name)}:page" value="{esc(f.get("page", 0) or "")}"'
                f' aria-label="{esc(label)} page" inputmode="numeric"{dis}></td>'
                f'<td><input class="quote" name="f:{esc(spec.name)}:quote" value="{esc(f.get("quote", ""))}"'
                f' aria-label="{esc(label)} quote"{dis}></td><td>{show}</td></tr>')
        tables = []
        for table in TABLES[s.doc_type]:
            cols = corr.table_columns(s.doc_type, table)
            body = []
            for i, row in enumerate(v.output.get(table) or [], start=1):
                cells = []
                for col in cols:
                    path = f"{table}/{i}/{col}"
                    mark = " corrected" if path in s.corrections else ""
                    cells.append(f'<td class="col-{esc(col)}{mark}"><input name="c:{esc(path)}" '
                                 f'value="{esc(row.get(col, ""))}" aria-label="{esc(path)}"{dis}></td>')
                body.append(f"<tr><td class=muted>p{esc(row.get('page', ''))}</td>{''.join(cells)}</tr>")
            flag = " flag" if table in v.flagged else ""
            tables.append(
                f'<h3 class="{flag.strip()}">{esc(table.replace("_", " ").capitalize())}</h3>'
                f'<div class="scroll"><table class="cells"><thead><tr><th>pg</th>'
                + "".join(f"<th>{esc(c.replace('_', ' '))}</th>" for c in cols)
                + f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>")
        note = ('<p class="muted small">Type the value exactly as printed. If you change a figure but not its '
                'quote, the quote moves to the line where the new value is printed. Every check runs again '
                'when you save.</p>')
        buttons = (f'<input type="hidden" name="csrf" value="{esc(self.csrf(user))}">'
                   f'<input type="hidden" name="version" value="{esc(v.version)}">'
                   f'<label class="block">Note (optional) <input name="note" maxlength="500"></label>'
                   f'<button type="submit">Save corrections and re-check</button>') if editable else ""
        return (f'<section class="fields"><h2>Figures</h2>{note if editable else ""}'
                f'<form method="post" action="/doc/{esc(s.document_id)}/save">'
                f'<table class="fieldtable"><thead><tr><th>Field</th><th>Value</th><th>Page</th><th>Quote</th>'
                f'<th></th></tr></thead><tbody>{"".join(rows)}</tbody></table>{"".join(tables)}{buttons}'
                f'</form></section>')

    def _source_html(self, v: ReviewView, focus: str | None, page: int) -> str:
        s = v.state
        if s.parsed is None:
            return '<section class="source" id="source"><h2>Source</h2><p class="muted">No text.</p></section>'
        f = (v.output or {}).get(focus) or {} if focus else {}
        value, quote_text = f.get("value", ""), f.get("quote", "")
        nav = " ".join(
            (f'<strong>{p.number}</strong>' if p.number == page else
             f'<a href="/doc/{esc(s.document_id)}?page={p.number}{"&field=" + esc(focus) if focus else ""}#source">'
             f'{p.number}</a>') for p in s.parsed.pages)
        text = next((p.text for p in s.parsed.pages if p.number == page), "")
        lines = [f"<mark>{esc(line)}</mark>" if _quoted(line, value, quote_text) else esc(line)
                 for line in text.splitlines()]
        img = ""
        if self.pdfs is not None and self.pdfs.path_for(s.source_uri, s.sha256) is not None:
            q = f"?field={quote(focus)}" if focus and int(f.get("page") or 0) == page else ""
            img = (f'<img class="pdf" src="/doc/{esc(s.document_id)}/page/{page}.png{esc(q)}" '
                   f'alt="Page {page} of {esc(Path(s.source_uri).name)}">')
        what = (f'Showing <strong>{esc(focus.replace("_", " "))}</strong>: "{esc(value)}" on page '
                f'{esc(f.get("page"))}' if focus else "Page text")
        return (f'<section class="source" id="source"><h2>Source page {page}</h2><p class="pages">Page {nav}</p>'
                f'<p class="small">{what}</p>{img}<details{" open" if not img else ""}><summary>Page text'
                f'</summary><pre class="pagetext">{chr(10).join(lines)}</pre></details></section>')

    def _decide_html(self, user: str, v: ReviewView) -> str:
        s = v.state
        hidden = (f'<input type="hidden" name="csrf" value="{esc(self.csrf(user))}">'
                  f'<input type="hidden" name="version" value="{esc(v.version)}">')
        blockers = v.blockers()
        if blockers:
            status = f'<p class="muted">Can\'t be approved yet: {esc("; ".join(blockers))}.</p>'
        else:
            status = '<p>Every check passes on the figures shown.</p>'
        if v.second_review:
            got = ", ".join(v.approvals) or "nobody yet"
            status += (f'<p class="warn">A large amount was corrected ({esc(", ".join(v.second_review))}), '
                       f'so two PM Controls Managers must approve. Approved so far: {esc(got)}.</p>')
        elif v.approvals:
            status += f'<p class="muted">Approved so far: {esc(", ".join(v.approvals))}.</p>'
        if user in v.approvals and not blockers:
            status += '<p class="muted">You\'ve approved this version; it waits for another PM Controls Manager.</p>'
        disabled = " disabled" if blockers or user in v.approvals else ""
        return (f'<section class="decide"><h2>Decide</h2><div class="decide-cols">'
                f'<form method="post" action="/doc/{esc(s.document_id)}/approve">{hidden}{status}'
                f'<label class="block">Note (optional) <input name="note" maxlength="500"></label>'
                f'<button type="submit" class="primary"{disabled}>Approve and publish</button></form>'
                f'<form method="post" action="/doc/{esc(s.document_id)}/reject">{hidden}'
                f'<p>Reject keeps it out of the chatbot for good. Say why, for the audit trail.</p>'
                f'<label class="block">Reason <textarea name="note" rows="2" maxlength="1000" required></textarea>'
                f'</label><button type="submit" class="danger">Reject</button></form></div></section>')

    def _match_html(self, user: str, v: ReviewView) -> str:
        s = v.state
        if s.doc_type not in FIELDS:
            return ""
        cands = {c.get("project_id"): c for c in s.candidates}
        options = []
        order = [p for p in cands if p in v.projects] + [p for p in v.projects if p not in cands]
        for pid in order:
            c = cands.get(pid)
            hint = f" (candidate: {', '.join(c.get('evidence') or [])})" if c else ""
            sel = " selected" if pid == (s.project_id or (order[0] if order else None)) else ""
            options.append(f'<option value="{esc(pid)}"{sel}>{esc(pid)} {esc(v.projects[pid])}{esc(hint)}</option>')
        needs_contract = s.doc_type in ("subcontract", "work_order", "change_order")
        contract = (f'<label>Contract <input name="contract_id" value="{esc(s.contract_id or "")}" '
                    f'placeholder="SC-2401-01"></label>') if needs_contract else ""
        co = (f'<label>Change order <input name="co_id" value="{esc(s.co_id or "")}" placeholder="CO-2401-003">'
              f'</label>') if s.doc_type == "change_order" else ""
        return (f'<section class="match"><h2>Project and contract</h2>'
                f'<p class="muted small">Change these when the file is on the wrong project or contract. '
                f'The checks run again against the new match.</p>'
                f'<form method="post" action="/doc/{esc(s.document_id)}/reassign">'
                f'<input type="hidden" name="csrf" value="{esc(self.csrf(user))}">'
                f'<input type="hidden" name="version" value="{esc(v.version)}">'
                f'<label>Project <select name="project_id">{"".join(options)}</select></label>{contract}{co}'
                f'<label>Note (optional) <input name="note" maxlength="500"></label>'
                f'<button type="submit">Save match</button></form></section>')

    def _history_html(self, v: ReviewView) -> str:
        if not v.state.actions:
            return '<section class="history"><h2>History</h2><p class="muted">No reviewer actions yet.</p></section>'
        rows = []
        for a in reversed(v.state.actions):
            when = a.at.strftime("%b %d, %Y %H:%M UTC") if hasattr(a, "at") and hasattr(a.at, "strftime") else ""
            rows.append(f"<tr><td>{esc(when)}</td><td>{esc(a.actor)}</td><td>{esc(a.action)}</td>"
                        f"<td>{esc(a.target or '')}</td><td>{esc(_show(a.old_value))}</td>"
                        f"<td>{esc(_show(a.new_value))}</td><td>{esc(a.note or '')}</td></tr>")
        return ('<section class="history"><h2>History</h2><div class="scroll"><table class="cells"><thead><tr>'
                '<th>When</th><th>Who</th><th>Action</th><th>What</th><th>Old</th><th>New</th><th>Note</th>'
                f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>')

    # -- images ---------------------------------------------------------------------
    def _image(self, user, document_id, page_no, query):
        view = self.service.view(user, document_id)
        s = view.state
        path = self.pdfs.path_for(s.source_uri, s.sha256) if self.pdfs else None
        if path is None:
            raise NotFound("The PDF isn't available.")
        field = (query.get("field") or [""])[0]
        f = (view.output or {}).get(field) or {} if field in (corr.field_names(s.doc_type) if s.doc_type in FIELDS
                                                             else []) else {}
        terms = []
        if f and int(f.get("page") or 0) == page_no:
            value, q = f.get("value") or "", f.get("quote") or ""
            before = q.split(value)[0].strip()[-40:].strip() if value and value in q else ""
            terms = [t for t in (value, before, q[:60]) if t]
        png = LocalPdfStore.render(path, page_no, terms)
        if png is None:
            raise NotFound("No such page.")
        return "200 OK", [("Content-Type", "image/png")], png

    # -- changes ---------------------------------------------------------------------
    def _post(self, environ, user, document_id, action):
        ctype = (environ.get("CONTENT_TYPE") or "").split(";")[0].strip().lower()
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = -1
        if ctype != "application/x-www-form-urlencoded" or not 0 <= length <= MAX_BODY:
            return self._page("400 Bad Request", "Bad request", "<p>That form couldn't be read.</p>", user)
        form = parse_qs(environ["wsgi.input"].read(length).decode("utf-8", "replace"), keep_blank_values=True)
        one = lambda k: (form.get(k) or [""])[0]  # noqa: E731
        if not hmac.compare_digest(one("csrf"), self.csrf(user)):
            return self._page("403 Forbidden", "Not allowed", "<p>The form expired. Reload the page and try "
                                                               "again.</p>", user)
        version, note = one("version"), one("note").strip() or None
        try:
            if action == "save":
                out = self.service.save_corrections(user, document_id, version, self._changes(form), note)
            elif action == "approve":
                out = self.service.approve(user, document_id, version, note)
            elif action == "reject":
                out = self.service.reject(user, document_id, version, note or "")
            else:
                out = self.service.reassign(user, document_id, version, one("project_id"), one("contract_id"),
                                            one("co_id"), note)
        except Conflict as exc:
            return self._doc(user, document_id, {}, error=str(exc), status="409 Conflict")
        except (NotFound, Forbidden):
            raise
        except (ReviewError, corr.CorrectionError) as exc:
            return self._doc(user, document_id, {}, error=str(exc), status="422 Unprocessable Entity")
        message = out.message
        if out.waiting_on_this:
            message += " Also waiting on this contract: " + ", ".join(Path(u).name for _, u in out.waiting_on_this) \
                       + ". Open them to re-run their checks."
        return self._doc(user, document_id, {}, message=message)

    @staticmethod
    def _changes(form) -> dict:
        fields: dict[str, dict] = {}
        changes: dict[str, object] = {}
        for key, values in form.items():
            if key.startswith("f:"):
                parts = key.split(":")
                if len(parts) == 3 and parts[2] in ("value", "page", "quote"):
                    fields.setdefault(parts[1], {})[parts[2]] = values[0]
            elif key.startswith("c:"):
                changes[key[2:]] = values[0]
        for name, f in fields.items():
            changes[name] = {"value": f.get("value", ""), "page": f.get("page", ""), "quote": f.get("quote", "")}
        return changes


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _quoted(line: str, value: str, quote_text: str) -> bool:
    """Mark a page line that holds the value inside the quote, or, when the
    value isn't printed (often the very error under review), the line the
    quote mostly comes from."""
    if value and corr._contains(line, value) and (
            not quote_text or corr._contains(quote_text, line) or corr._contains(line, quote_text)):
        return True
    lw, qw = _words(line), _words(quote_text)
    return len(lw) >= 3 and len(lw & qw) >= 0.7 * len(lw)


def _short(text: str, n: int) -> str:
    text = text or ""
    return text if len(text) <= n else text[: n - 1] + "…"


def _show(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        if set(value) <= {"value", "page", "quote"}:
            return f'{value.get("value", "")} (p{value.get("page", "")})'
        return ", ".join(f"{k}: {v}" for k, v in value.items() if v is not None)
    return str(value)
