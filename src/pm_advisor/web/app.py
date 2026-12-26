"""The chat web page (component 13): sign-in, chat, citation links to PDFs.

    app = ChatWebApp(ask=..., access=AccessService(...), identify=EasyAuth(), documents=..., pdfs=FolderPdfStore(root),
                     secret=..., sign_in_url=EasyAuth.sign_in_url, sign_out_url=EasyAuth.sign_out_url)

Pages and endpoints:
  GET  /                            the chat page: who you are, which projects you can ask about and how
                                    fresh that list is
  POST /                            ask a question; the page comes back with the answer, its numbered
                                    sources and notes, under the earlier questions
  GET  /doc/<document id>?page=N    a cited source: looks the document up in the PM's projects, asks
                                    Simplifier (user-have-access-to-project), then sends a link that
                                    works for 5 minutes and only for this user
  GET  /pdf/<id>/<expiry>/<sig>     the PDF behind that link
  POST /access/refresh              Simplifier's "the mapping changed" call (bearer token): forget cached
                                    lists, for one login {"login": ...} or everyone
  GET  /health

Server-rendered HTML; the only script is static/chat.js (shows that a
question is being looked up). Everything shown is HTML-escaped, the
Content-Security-Policy allows only this site's own CSS and script, forms carry
a token tied to the user, and the earlier conversation travels in a hidden
field signed for this user so a page can't feed the chatbot made-up history.
Questions and answers are not logged.

Each request except /health and /static is the root span of its trace
(pm_advisor.ops.tracing), so a question's trace starts here and holds the
access check, the chatbot's Claude and tool calls and the answer check.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import html
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, quote
from zoneinfo import ZoneInfo

from pm_advisor.chat.access import MAX_AGE
from pm_advisor.ops.tracing import Status, StatusCode, current_span, fail, server_span, set_attributes
from pm_advisor.web.auth import Identity

log = logging.getLogger("pm_advisor.web")

STATIC = Path(__file__).with_name("static")
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROUTE_DOC = re.compile(rf"^/doc/({UUID})$")
ROUTE_PDF = re.compile(rf"^/pdf/({UUID})/([0-9]{{10}})/([0-9a-f]{{64}})$")
MAX_BODY = 400_000
MAX_QUESTION = 2_000
MAX_TURNS = 10
LINK_LIFETIME = dt.timedelta(minutes=5)
HTML_HEADERS = [
    ("Content-Type", "text/html; charset=utf-8"),
    ("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
    ("X-Frame-Options", "DENY"),
]
DENIED = {
    "not_assigned": "This document belongs to a project that isn't in your Simplifier project list.",
    "not_confirmed": "Simplifier doesn't list you on this document's project, so I can't open it.",
    "unavailable": "I can't reach Simplifier to confirm your access right now, so I can't open the PDF. "
                   "Try again in a few minutes.",
    "unmapped": "Your sign-in isn't linked to a user in Simplifier yet.",
}


def route_template(path: str) -> str:
    """The path with its IDs taken out, as span names and http.route."""
    if path in ("/", "/access/refresh", "/dev/sign-in", "/dev/sign-out"):
        return path
    if ROUTE_DOC.match(path):
        return "/doc/{document_id}"
    if ROUTE_PDF.match(path):
        return "/pdf/{document_id}/{expires}/{signature}"
    return "/{other}"


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


@dataclass
class DocRef:
    document_id: str
    project_id: str
    source_uri: str

    @property
    def file_name(self) -> str:
        return self.source_uri.rsplit("/", 1)[-1]


class FolderPdfStore:
    """PDFs under one folder laid out like the library (the sample folder now;
    the Blob Storage copies once SharePoint sync lands, step 8, where the
    short-lived link becomes a user-delegation SAS URL)."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def read(self, source_uri: str) -> bytes | None:
        try:
            path = (self.root / source_uri).resolve()
            path.relative_to(self.root)
        except (ValueError, OSError):
            return None
        if not path.is_file() or path.suffix.lower() != ".pdf":
            return None
        return path.read_bytes()


class ChatWebApp:
    def __init__(self, *, ask: Callable, access, identify: Callable, documents: Callable, pdfs,
                 secret: bytes, sign_in_url: str, sign_out_url: str, project_names: Callable | None = None,
                 refresh_token: str | None = None, dev=None, clock=None, tz: str = "America/Los_Angeles",
                 notice: str | None = None, suggestions: Callable | None = None, suggestions_title: str = ""):
        """ask(login, question, history) -> Answer (pm_advisor.chat.agent);
        access: AccessService (allowed, can_open, forget);
        documents(allowed_projects, document_id) -> DocRef | None, run as the chatbot login;
        project_names(allowed_projects) -> {project_id: name};
        notice: a line shown at the top of every page (the local demo says which model answers);
        suggestions(identity) -> questions to offer as one-click buttons, under suggestions_title."""
        self.ask, self.access, self.identify, self.documents, self.pdfs = ask, access, identify, documents, pdfs
        self.secret, self.sign_in_url, self.sign_out_url = secret, sign_in_url, sign_out_url
        self.project_names = project_names or (lambda projects: {})
        self.refresh_token, self.dev = refresh_token, dev
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.tz = ZoneInfo(tz)
        self.notice, self.suggestions, self.suggestions_title = notice, suggestions, suggestions_title

    # -- WSGI ------------------------------------------------------------------------------

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/")
        if path == "/health" or path.startswith("/static/"):
            status, headers, body = self._handle(environ)       # probes and files: no trace
        else:
            method, route = environ.get("REQUEST_METHOD", "GET"), route_template(path)
            with server_span(environ, f"{method} {route}", route=route) as s:
                status, headers, body = self._handle(environ)
                code = int(status.split()[0])
                set_attributes(s, **{"http.response.status_code": code})
                if code >= 500:
                    s.set_status(Status(StatusCode.ERROR, status))
        start_response(status, headers)
        return [body]

    def _handle(self, environ):
        try:
            return self._route(environ)
        except Exception as exc:
            fail(current_span(), exc)
            log.exception("web request failed path=%s", environ.get("PATH_INFO"))
            return self._page("500 Internal Server Error", None, "<p>Something went wrong. Try again.</p>")

    def _route(self, environ):
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "/")
        if path == "/health":
            return "200 OK", [("Content-Type", "application/json")], b'{"ok": true}'
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/access/refresh" and method == "POST":
            return self._refresh(environ)
        if self.dev and path.startswith("/dev/"):
            return self._dev(environ, method, path)
        user = self.identify(environ)
        if user is not None:
            # user.id too: the name Langfuse lists people under.
            set_attributes(current_span(), **{"enduser.id": user.login, "user.id": user.login})
        if user is None:
            return "302 Found", [("Location", self.sign_in_url), ("Cache-Control", "no-store")], b""
        if path == "/":
            if method == "GET":
                return self._chat(user, [])
            if method == "POST":
                return self._ask(environ, user)
            return self._text("405 Method Not Allowed", "use GET or POST")
        m = ROUTE_DOC.match(path)
        if m and method == "GET":
            return self._open_doc(environ, user, m.group(1))
        m = ROUTE_PDF.match(path)
        if m and method == "GET":
            return self._pdf(user, *m.groups())
        return self._page("404 Not Found", user, "<p>There's no page here. <a href='/'>Back to the chat</a>.</p>")

    # -- the chat page ------------------------------------------------------------------------

    def _ask(self, environ, user: Identity):
        form = self._form(environ)
        if form is None:
            return self._text("413 Payload Too Large", "that was too much to send at once")
        if not hmac.compare_digest(form.get("csrf", ""), self._csrf(user)):
            return self._text("403 Forbidden", "the form expired; reload the page")
        turns = self._unseal(user, form.get("history", ""))
        question = (form.get("question") or "").strip()
        if not question:
            return self._chat(user, turns)
        if len(question) > MAX_QUESTION:
            return self._chat(user, turns, error=f"Questions can be up to {MAX_QUESTION:,} characters.")
        if not self._can_ask(self.access.allowed(user.login)):
            return self._chat(user, turns, keep=question)     # the banner says why
        history = [(t["q"], t["a"]) for t in turns]
        try:
            answer = self.ask(user.login, question, history)
        except Exception as exc:
            fail(current_span(), exc)
            log.exception("chat failed user=%s", user.login)
            return self._chat(user, turns, error="I couldn't answer that just now. Try again in a minute.",
                              keep=question)
        notes = list(answer.notes)
        turns = (turns + [{"q": question, "a": self._body(answer.text, notes), "status": answer.status,
                           "sources": [self._slim(s) for s in answer.sources],
                           # The page's banner already says how old the access list is, in local time.
                           "notes": [n for n in notes if not n.startswith("Your project access as of")]}])[-MAX_TURNS:]
        set_attributes(current_span(), **{"pm.status": answer.status, "pm.sources": len(answer.sources),
                                          "pm.history_turns": len(history)})
        log.info("web asked user=%s status=%s sources=%d", user.login, answer.status, len(answer.sources))
        return self._chat(user, turns)

    @staticmethod
    def _body(text: str, notes: list[str]) -> str:
        """The chatbot's text without the plain-text source list and notes it
        appends (for the API and the command line); the page shows both as lists."""
        if notes and text.endswith("\n\n" + "\n".join(notes)):
            text = text[: -len("\n\n" + "\n".join(notes))]
        return text.split("\n\nSources:\n", 1)[0].rstrip()

    @staticmethod
    def _slim(src: dict) -> dict:
        keep = ("document_id", "document", "file", "project_id", "page_start", "page_end")
        return {k: src.get(k) for k in keep}

    def _chat(self, user: Identity, turns: list[dict], error: str | None = None, keep: str = ""):
        acc = self.access.allowed(user.login)
        parts = [self._access_banner(acc)]
        if turns:
            parts.append("<ol class='turns'>")
            parts += [self._turn(t) for t in turns]
            parts.append("</ol>")
        else:
            parts.append("<p class='hint'>Ask about contract values, change orders, schedule of values lines, "
                         "vendors or contract terms on your projects. Every figure links to the page it "
                         "comes from.</p>")
        if error:
            parts.append(f"<p class='error' role='alert'>{esc(error)}</p>")
        disabled = "" if self._can_ask(acc) else " disabled"
        parts.append(
            f"<form method='post' action='/' class='ask' id='ask'>"
            f"<input type='hidden' name='csrf' value='{esc(self._csrf(user))}'>"
            f"<input type='hidden' name='history' value='{esc(self._seal(user, turns))}'>"
            f"<label for='q'>Your question</label>"
            f"<textarea id='q' name='question' rows='3' maxlength='{MAX_QUESTION}' required{disabled}>"
            f"{esc(keep)}</textarea>"
            f"<div class='row'><button type='submit'{disabled}>Ask</button>"
            f"<span class='working' id='working' hidden>Looking that up. This can take up to a minute.</span>"
            f"{'' if not turns else '<a class=new href=/>Start over</a>'}</div></form>")
        if self._can_ask(acc):
            parts.append(self._suggestions_html(user, turns))
        return self._page("200 OK", user, "\n".join(parts))

    def _suggestions_html(self, user: Identity, turns: list[dict]) -> str:
        """Questions to ask with one click: each is a submit button of one form
        that carries the same token and history as the question box."""
        if self.suggestions is None:
            return ""
        try:
            questions = [q for q in self.suggestions(user) if isinstance(q, str) and q.strip()]
        except Exception:
            log.exception("suggestions failed")
            return ""
        if not questions:
            return ""
        buttons = "".join(f"<li><button name='question' value='{esc(q)}'>{esc(q)}</button></li>" for q in questions)
        title = esc(self.suggestions_title or "Questions to try")
        return (f"<details class='suggest'{'' if turns else ' open'}><summary>{title} ({len(questions)})</summary>"
                f"<form method='post' action='/' id='suggest'>"
                f"<input type='hidden' name='csrf' value='{esc(self._csrf(user))}'>"
                f"<input type='hidden' name='history' value='{esc(self._seal(user, turns))}'>"
                f"<ul>{buttons}</ul></form></details>")

    @staticmethod
    def _max_age():
        return MAX_AGE

    def _can_ask(self, acc) -> bool:
        return bool(not acc.problem and acc.projects and acc.age(self.clock()) <= MAX_AGE)

    def _when(self, t: dt.datetime) -> str:
        local = t.astimezone(self.tz)
        today = self.clock().astimezone(self.tz).date()
        clock = f"{local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"
        if local.date() == today:
            return f"{clock} today"
        return f"{clock} on {local:%B} {local.day}"

    def _access_banner(self, acc) -> str:
        now = self.clock()
        if acc.problem == "unmapped":
            return ("<section class='access bad'><p>Your sign-in isn't linked to a user in Simplifier yet, so "
                    "there are no projects to ask about. Ask the Simplifier admin to link your account.</p></section>")
        if acc.problem:
            return ("<section class='access bad'><p>I can't reach Simplifier to check your project access, and "
                    "there's no saved list for you yet. Try again once Simplifier is back.</p></section>")
        if acc.age(now) > self._max_age():
            return (f"<section class='access bad'><p>I can't reach Simplifier, and your last saved project list is "
                    f"from {esc(self._when(acc.fetched_at))}, more than 8 hours ago, so I can't answer until "
                    f"Simplifier is back.</p></section>")
        if not acc.projects:
            return ("<section class='access bad'><p>Simplifier lists no projects for you yet, so there's nothing to "
                    "ask about.</p></section>")
        names = {}
        try:
            names = self.project_names(acc.projects) or {}
        except Exception:
            log.exception("project names failed")
        items = "".join(f"<li><b>{esc(p)}</b> {esc(names.get(p, ''))}</li>" for p in acc.projects)
        if acc.source == "saved list":
            when = (f"<p class='stale'>Simplifier isn't answering, so this is your project list as of "
                    f"{esc(self._when(acc.fetched_at))}.</p>")
        else:
            when = f"<p class='fresh'>From Simplifier at {esc(self._when(acc.fetched_at))}.</p>"
        n = len(acc.projects)
        return (f"<section class='access'><h2>You can ask about {n} project{'s' if n != 1 else ''}</h2>"
                f"<ul>{items}</ul>{when}</section>")

    def _turn(self, t: dict) -> str:
        sources = t.get("sources") or []
        body = self._answer_html(t.get("a", ""), len(sources))
        out = [f"<li class='turn'><p class='q'>{esc(t.get('q'))}</p><div class='a {esc(t.get('status'))}'>{body}"]
        if sources:
            out.append("<ol class='sources'>")
            for i, s in enumerate(sources, start=1):
                p1, p2 = s.get("page_start") or 1, s.get("page_end") or s.get("page_start") or 1
                pages = f"page {p1}" if p1 == p2 else f"pages {p1} to {p2}"
                href = f"/doc/{quote(str(s.get('document_id')))}?page={int(p1)}"
                out.append(f"<li id='src-{i}'><a href='{esc(href)}' target='_blank' rel='noopener'>"
                           f"{esc(s.get('file') or s.get('document'))}</a>, {esc(pages)}</li>")
            out.append("</ol>")
        notes = t.get("notes") or []
        if notes:
            out.append("<ul class='notes'>" + "".join(f"<li>{esc(n)}</li>" for n in notes) + "</ul>")
        out.append("</div></li>")
        return "".join(out)

    @staticmethod
    def _answer_html(text: str, n_sources: int) -> str:
        """Escape, keep paragraphs and simple lists, and link [1], [2, 3] to the source list."""
        def link(m):
            nums = [x.strip() for x in m.group(1).split(",")]
            if not all(x.isdigit() and 1 <= int(x) <= n_sources for x in nums):
                return m.group(0)
            return "<sup>" + ", ".join(f"<a href='#src-{x}'>[{x}]</a>" for x in nums) + "</sup>"
        paras = []
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = [ln for ln in block.split("\n") if ln.strip()]
            if lines and all(re.match(r"^\s*[-*•]\s+", ln) for ln in lines):
                items = "".join("<li>" + re.sub(r"\[([0-9, ]+)\]", link, esc(re.sub(r"^\s*[-*•]\s+", "", ln)))
                                + "</li>" for ln in lines)
                paras.append(f"<ul>{items}</ul>")
            else:
                paras.append("<p>" + "<br>".join(re.sub(r"\[([0-9, ]+)\]", link, esc(ln)) for ln in lines) + "</p>")
        return "".join(paras)

    # -- citations ---------------------------------------------------------------------------

    def _open_doc(self, environ, user: Identity, document_id: str):
        page = 1
        try:
            page = max(1, min(9999, int((parse_qs(environ.get("QUERY_STRING") or "").get("page") or ["1"])[0])))
        except ValueError:
            pass
        acc = self.access.allowed(user.login)
        if not self._can_ask(acc):
            reason = "unmapped" if acc.problem == "unmapped" else \
                "not_assigned" if not (acc.problem or acc.age(self.clock()) > MAX_AGE) else "unavailable"
            return self._page("503 Service Unavailable" if reason == "unavailable" else "403 Forbidden", user,
                              f"<p>{esc(DENIED[reason])}</p><p><a href='/'>Back to the chat</a></p>")
        doc = self.documents(acc.projects, document_id)
        if doc is None:
            log.info("web open_missing user=%s document=%s", user.login, document_id)
            return self._page("404 Not Found", user, "<p>That document isn't in your projects, or it was "
                                                     "replaced. <a href='/'>Back to the chat</a>.</p>")
        decision = self.access.can_open(user.login, doc.project_id)
        if not decision.ok:
            log.info("web open_denied user=%s project=%s reason=%s", user.login, doc.project_id, decision.reason)
            status = "503 Service Unavailable" if decision.reason == "unavailable" else "403 Forbidden"
            return self._page(status, user, f"<p>{esc(DENIED.get(decision.reason, DENIED['not_confirmed']))}</p>"
                                            "<p><a href='/'>Back to the chat</a></p>")
        expires = int((self.clock() + LINK_LIFETIME).timestamp())
        sig = self._link_sig(user.login, document_id, expires)
        log.info("web open user=%s project=%s document=%s", user.login, doc.project_id, document_id)
        return "303 See Other", [("Location", f"/pdf/{document_id}/{expires}/{sig}#page={page}"),
                                 ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")], b""

    def _pdf(self, user: Identity, document_id: str, expires: str, sig: str):
        if not hmac.compare_digest(sig, self._link_sig(user.login, document_id, int(expires))):
            return self._page("403 Forbidden", user, "<p>This link isn't yours. Open the source from the chat "
                                                     "again.</p>")
        if int(expires) < self.clock().timestamp():
            return self._page("403 Forbidden", user, "<p>This link has expired. Open the source from the chat "
                                                     "again.</p>")
        acc = self.access.allowed(user.login)
        doc = self.documents(acc.projects, document_id) if self._can_ask(acc) else None
        data = self.pdfs.read(doc.source_uri) if doc else None
        if data is None:
            return self._page("404 Not Found", user, "<p>That PDF isn't available.</p>")
        name = re.sub(r"[^A-Za-z0-9._-]", "_", doc.file_name)
        return "200 OK", [("Content-Type", "application/pdf"), ("Content-Length", str(len(data))),
                          ("Content-Disposition", f'inline; filename="{name}"'), ("Cache-Control", "private, no-store"),
                          ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")], data

    def _link_sig(self, login: str, document_id: str, expires: int) -> str:
        return hmac.new(self.secret, f"pdf|{login}|{document_id}|{expires}".encode(), hashlib.sha256).hexdigest()

    # -- Simplifier's refresh call -------------------------------------------------------------

    def _refresh(self, environ):
        if not self.refresh_token:
            return self._text("404 Not Found", "not enabled")
        got = (environ.get("HTTP_AUTHORIZATION") or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(got.encode(), self.refresh_token.encode()):
            return self._text("401 Unauthorized", "bad token")
        login = None
        try:
            length = min(int(environ.get("CONTENT_LENGTH") or 0), 4096)
            if length:
                login = (json.loads(environ["wsgi.input"].read(length)) or {}).get("login")
        except (ValueError, AttributeError, TypeError):
            return self._text("400 Bad Request", 'send {"login": "..."} or nothing')
        self.access.forget(login if isinstance(login, str) and login else None)
        log.info("web access_refresh scope=%s", "one" if login else "all")
        return "200 OK", [("Content-Type", "application/json")], b'{"ok": true}'

    # -- dev sign-in ----------------------------------------------------------------------------

    def _dev(self, environ, method, path):
        dev = self.dev
        if path == "/dev/sign-out":
            return "302 Found", [("Location", "/dev/sign-in"), dev.clear_header()], b""
        if path != "/dev/sign-in":
            return self._text("404 Not Found", "not found")
        if method == "POST":
            form = self._form(environ) or {}
            login = (form.get("login") or "").strip().lower()
            if not login or len(login) > 200:
                return self._text("400 Bad Request", "pick a person")
            return "303 See Other", [("Location", "/"), dev.cookie_header(login)], b""
        people = "".join(
            f"<li><button name='login' value='{esc(login)}'>{esc(name)}</button> <small>{esc(login)}</small></li>"
            for login, name in sorted(dev.people.items(), key=lambda kv: kv[1]))
        body = ("<section class='signin'><h2>Sign in (local test)</h2><p>In Azure this page is Microsoft "
                "sign-in. Here, pick a sample person, or type any login to try one Simplifier doesn't know.</p>"
                f"<form method='post' action='/dev/sign-in'><ul class='people'>{people}</ul></form>"
                "<form method='post' action='/dev/sign-in' class='other'><label for='l'>Other login</label>"
                "<input id='l' name='login' type='email'><button>Sign in</button></form></section>")
        return self._page("200 OK", None, body)

    # -- helpers ---------------------------------------------------------------------------------

    def _csrf(self, user: Identity) -> str:
        return hmac.new(self.secret, f"csrf|{user.login}".encode(), hashlib.sha256).hexdigest()

    def _seal(self, user: Identity, turns: list[dict]) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(turns, separators=(",", ":")).encode()).decode()
        mac = hmac.new(self.secret, f"hist|{user.login}|{raw}".encode(), hashlib.sha256).hexdigest()
        return f"{raw}.{mac}"

    def _unseal(self, user: Identity, sealed: str) -> list[dict]:
        if not sealed or "." not in sealed:
            return []
        raw, mac = sealed.rsplit(".", 1)
        good = hmac.new(self.secret, f"hist|{user.login}|{raw}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac, good):
            log.warning("web history_bad_signature user=%s", user.login)
            return []
        try:
            turns = json.loads(base64.urlsafe_b64decode(raw))
        except ValueError:
            return []
        return [t for t in turns if isinstance(t, dict) and isinstance(t.get("q"), str)
                and isinstance(t.get("a"), str)][-MAX_TURNS:] if isinstance(turns, list) else []

    @staticmethod
    def _form(environ) -> dict[str, str] | None:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            return None
        raw = environ["wsgi.input"].read(length).decode("utf-8", "replace") if length > 0 else ""
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def _static(self, name: str):
        types = {"chat.css": "text/css; charset=utf-8", "chat.js": "text/javascript; charset=utf-8"}
        if name not in types:
            return self._text("404 Not Found", "not found")
        return "200 OK", [("Content-Type", types[name]), ("Cache-Control", "public, max-age=300"),
                          ("X-Content-Type-Options", "nosniff")], (STATIC / name).read_bytes()

    @staticmethod
    def _text(status: str, message: str):
        return status, [("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store")], \
            message.encode()

    def _page(self, status: str, user: Identity | None, body: str):
        who = ""
        if user is not None:
            who = (f"<div class='who'>{esc(user.name)} <small>{esc(user.login)}</small> "
                   f"<a href='{esc(self.sign_out_url)}'>Sign out</a></div>")
        doc = ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
               "<meta name='viewport' content='width=device-width, initial-scale=1'>"
               "<title>PM advisor</title><link rel='stylesheet' href='/static/chat.css'>"
               "<script src='/static/chat.js' defer></script></head><body>"
               f"<header><h1>PM advisor</h1>{who}</header>"
               + (f"<p class='notice'>{esc(self.notice)}</p>" if self.notice else "")
               + f"<main>{body}</main></body></html>")
        return status, list(HTML_HEADERS), doc.encode()
