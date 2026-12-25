"""A stand-in Simplifier on localhost, for tests and the local demo.

It serves the two read endpoints the design names, from the sample's
pm_access.csv, plus a login lookup and a project list so both open questions
to the Simplifier team can be exercised:

    GET /assigned-projects-by-PM/{pmId}            ["PRJ-2401", "PRJ-2403"]
    GET /user-have-access-to-project/{projectId}   ["PM-104", "PX-201"]
    GET /pm-id-by-login/{login}                    {"pmId": "PM-104"}     (made up: to confirm with Simplifier)
    GET /projects                                  [{"projectId": "PRJ-2401", "name": "..."}]

Every request must carry the service user's token (SimplifierToken) and API
key (SimplifierApiKey). switch_off() makes it refuse connections, as when
Simplifier is down; slow_down(s) makes it answer late, as when it is slow.
The real Simplifier's response shapes are not known yet; these are
assumptions the client is written to tolerate.
"""

from __future__ import annotations

import csv
import json
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_SAMPLE_DIR = Path(__file__).resolve().parents[3] / "testdata" / "sample-pdfs"

TOKEN, API_KEY = "fake-service-user-token", "fake-api-key"


def sample_directory(sample_dir: Path = DEFAULT_SAMPLE_DIR):
    """(access {pmId: [projects]}, logins {email: pmId}, names {pmId: name}, projects {id: name})."""
    access: dict[str, list[str]] = {}
    names: dict[str, str] = {}
    with (sample_dir / "manifest-csv" / "pm_access.csv").open(newline="") as fh:
        for row in csv.DictReader(fh):
            access.setdefault(row["user_id"], []).append(row["project_number"])
            names[row["user_id"]] = row["name"]
    manifest = json.loads((sample_dir / "manifest.json").read_text())
    people = list(manifest.get("pms", [])) + [manifest["project_executive"]]
    logins = {p["email"].lower(): p["pm_id"] for p in people if p.get("email")}
    projects = {}
    with (sample_dir / "manifest-csv" / "projects.csv").open(newline="") as fh:
        for row in csv.DictReader(fh):
            projects[row.get("project_id") or row.get("project_number")] = row.get("name") or ""
    return access, logins, names, projects


class FakeSimplifier:
    def __init__(self, access=None, logins=None, projects=None, token=TOKEN, api_key=API_KEY):
        if access is None:
            access, sample_logins, _, sample_projects = sample_directory()
            logins = sample_logins if logins is None else logins
            projects = sample_projects if projects is None else projects
        self.access = {k: sorted(set(v)) for k, v in access.items()}
        self.logins = {k.lower(): v for k, v in (logins or {}).items()}
        self.projects = dict(projects or {})
        self.token, self.api_key = token, api_key
        self.delay_s = 0.0
        self.requests: list[str] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int | None = None

    # -- control ------------------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def start(self, port: int = 0) -> "FakeSimplifier":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def do_GET(self):
                fake.requests.append(self.path)
                if fake.delay_s:
                    time.sleep(fake.delay_s)
                if self.headers.get("SimplifierToken") != fake.token or \
                        (fake.api_key and self.headers.get("SimplifierApiKey") != fake.api_key):
                    return self._send(401, {"error": "unauthorized"})
                status, body = fake.answer(self.path)
                self._send(status, body)

            def _send(self, status, body):
                data = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except ConnectionError:   # the client gave up; on Windows a timeout is WinError 10053
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", port or self.port or 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def switch_off(self) -> None:
        """Simplifier is down: the port refuses connections."""
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def switch_on(self) -> None:
        if self._httpd is None:
            self.start(self.port or 0)

    def slow_down(self, seconds: float) -> None:
        self.delay_s = seconds

    stop = switch_off

    def is_up(self) -> bool:
        if self._httpd is None:
            return False
        with socket.socket() as s:
            return s.connect_ex(("127.0.0.1", self.port)) == 0

    # -- the endpoints --------------------------------------------------------------------

    def answer(self, raw_path: str):
        path = urllib.parse.urlsplit(raw_path).path.strip("/")
        parts = [urllib.parse.unquote(p) for p in path.split("/")]
        if len(parts) == 2 and parts[0] == "assigned-projects-by-PM":
            if parts[1] not in self.access:
                return 404, {"error": "unknown pmId"}
            return 200, self.access[parts[1]]
        if len(parts) == 2 and parts[0] == "user-have-access-to-project":
            users = sorted(u for u, ps in self.access.items() if parts[1] in ps)
            return (200, users) if users else (404, {"error": "unknown project"})
        if len(parts) == 2 and parts[0] == "pm-id-by-login":
            pm = self.logins.get(parts[1].lower())
            return (200, {"pmId": pm}) if pm else (404, {"error": "no user for that login"})
        if parts == ["projects"]:
            return 200, [{"projectId": k, "name": v} for k, v in sorted(self.projects.items())]
        return 404, {"error": "no such endpoint"}
