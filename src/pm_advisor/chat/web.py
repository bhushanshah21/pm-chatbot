"""The chatbot API: a small WSGI app with one JSON endpoint.

    POST /ask     {"question": "...", "history": [["earlier question", "earlier answer"], ...]}
                  -> {"answer": "...", "status": "answered", "sources": [...], "notes": [...]}
    GET  /health  -> {"ok": true}

The web app (component 13, step 7) calls this. Who is asking comes from
identify(environ): behind Azure Container Apps authentication that is a
header the platform sets; locally a fixed dev user. Until the Simplifier
access service maps a sign-in to a pmId, the identity is the sample user ID
itself (PM-104). The question text is never logged. POST /ask is the root
span of the question's trace (pm_advisor.ops.tracing), and the answer carries
its "trace_id" when tracing is on.
"""

from __future__ import annotations

import json
import logging

from pm_advisor.ops.tracing import Status, StatusCode, current_span, fail, server_span, set_attributes

log = logging.getLogger("pm_advisor.chat.web")

MAX_BODY = 20_000
MAX_QUESTION = 2_000
MAX_HISTORY = 10
HEADERS = [("Content-Type", "application/json"), ("Cache-Control", "no-store"),
           ("X-Content-Type-Options", "nosniff")]


class ChatApp:
    def __init__(self, service_for_request, identify):
        """service_for_request() returns a context manager yielding a
        ChatService on a fresh connection (one per request)."""
        self.service_for_request, self.identify = service_for_request, identify

    def __call__(self, environ, start_response):
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "/")
        if path == "/health":
            status, body = self._handle(environ)
        else:
            route = "/ask" if path == "/ask" else "/{other}"
            with server_span(environ, f"{method} {route}", route=route) as s:
                status, body = self._handle(environ)
                code = int(status.split()[0])
                set_attributes(s, **{"http.response.status_code": code})
                if code >= 500:
                    s.set_status(Status(StatusCode.ERROR, status))
        start_response(status, HEADERS)
        return [json.dumps(body).encode()]

    def _handle(self, environ):
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "/")
        if path == "/health" and method == "GET":
            return "200 OK", {"ok": True}
        if path != "/ask":
            return "404 Not Found", {"error": "not found"}
        if method != "POST":
            return "405 Method Not Allowed", {"error": "use POST"}
        user = self.identify(environ)
        if not user:
            return "401 Unauthorized", {"error": "not signed in"}
        set_attributes(current_span(), **{"enduser.id": user})
        if not (environ.get("CONTENT_TYPE") or "").startswith("application/json"):
            return "415 Unsupported Media Type", {"error": "send JSON"}
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return "413 Payload Too Large", {"error": f"body must be 1 to {MAX_BODY} bytes"}
        try:
            req = json.loads(environ["wsgi.input"].read(length))
            question = req["question"]
            history = req.get("history") or []
            assert isinstance(question, str) and 0 < len(question.strip()) <= MAX_QUESTION
            assert isinstance(history, list) and len(history) <= MAX_HISTORY
            history = [(str(q), str(a)) for q, a in history]
        except (ValueError, KeyError, TypeError, AssertionError):
            return "400 Bad Request", {"error": f"expected {{\"question\": text up to {MAX_QUESTION} characters, "
                                                f"\"history\": up to {MAX_HISTORY} [question, answer] pairs}}"}
        try:
            with self.service_for_request() as service:
                answer = service.ask(user, question.strip(), history)
        except Exception as exc:
            fail(current_span(), exc)
            log.exception("chat request failed for user=%s", user)
            return "500 Internal Server Error", {"error": "something went wrong; try again"}
        return "200 OK", answer.to_json()
