"""Drive the review screen the way a browser would, with no server. No database."""

from __future__ import annotations

import io
import re
from html import unescape
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

from pm_advisor.review.roles import StaticRoleSource
from pm_advisor.review.web import ReviewApp

REVIEWER = "controls.manager@example.com"
SECOND = "second.reviewer@example.com"
PM = "pm.104@example.com"
ROLES = StaticRoleSource([(REVIEWER, "PM Controls Manager"), (SECOND, "PM Controls Manager"),
                          (PM, "Project Manager")])


class Browser:
    """One signed-in user (the platform's sign-in header) using the app."""

    def __init__(self, app: ReviewApp, user: str | None):
        self.app, self.user = app, user

    def request(self, method: str, path: str, form: dict | None = None, query: str = "") -> tuple[str, dict, bytes]:
        environ: dict = {}
        setup_testing_defaults(environ)
        body = urlencode(form or {}, doseq=True).encode()
        environ.update({"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
                        "wsgi.input": io.BytesIO(body), "CONTENT_LENGTH": str(len(body)),
                        "CONTENT_TYPE": "application/x-www-form-urlencoded"})
        if self.user is not None:
            environ["HTTP_X_MS_CLIENT_PRINCIPAL_NAME"] = self.user
        out = {}

        def start_response(status, headers):
            out["status"], out["headers"] = status, dict(headers)

        data = b"".join(self.app(environ, start_response))
        return out["status"], out["headers"], data

    def get(self, path: str, query: str = ""):
        return self.request("GET", path, query=query)

    def page(self, path: str, query: str = "") -> str:
        status, _, body = self.get(path, query)
        assert status.startswith("200"), (status, body[:500])
        return body.decode()

    def post(self, path: str, form: dict):
        return self.request("POST", path, form)

    def form_of(self, html: str, action: str) -> dict:
        """The fields of the form posting to action, as the browser would send them."""
        m = re.search(r'<form method="post" action="' + re.escape(action) + r'">(.*?)</form>', html, re.S)
        assert m, f"no form for {action}"
        fields = {}
        for tag in re.findall(r"<input [^>]*>", m[1]):
            name = re.search(r'name="([^"]*)"', tag)
            if not name or " disabled" in tag:
                continue
            value = re.search(r'value="([^"]*)"', tag)
            fields[unescape(name[1])] = unescape(value[1]) if value else ""
        for name, value in re.findall(r'<select name="([^"]*)">.*?<option value="([^"]*)" selected', m[1], re.S):
            fields[unescape(name)] = unescape(value)
        return fields


def doc_link(queue_html: str, file_name: str) -> str:
    m = re.search(r'<a href="(/doc/[0-9a-f-]{36})">' + re.escape(file_name) + "</a>", queue_html)
    assert m, f"{file_name} is not in the queue"
    return m[1]
