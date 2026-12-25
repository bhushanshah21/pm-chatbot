"""A SharePoint document library in memory, for tests and demos.

It answers the delta query the way Graph does: a full listing without a
token, then only what changed since the token, with deleted items carrying a
"deleted" facet, no paths, and a folder rename returning only the folder.
It can send change notifications to subscribers, drop them (to test the
nightly sweep), expire delta tokens (410 Gone) and serve file contents.

    drive = SimulatedDrive(clock=lambda: now)
    drive.upload("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf", pdf_bytes)
    drive.rename("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf", "SC-2401-01_TerraFirm.pdf")
    drive.delete("PRJ-2401_Harborview/02_contracts/SC-2401-01_TerraFirm.pdf")

FakeGraphServer serves a SimulatedDrive over HTTP with Graph's URLs, so the
real Graph client can be tested end to end.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import itertools
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit

from pm_advisor.sync.items import DeltaExpired, DeltaPage, DriveItem

ROOT_ID = "root-item"


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _Item:
    item_id: str
    name: str
    parent_id: str | None
    is_folder: bool
    content: bytes = b""
    version: int = 1
    content_version: int = 1
    modified_at: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    deleted: bool = False
    seq: int = 0                      # last change number, for delta


class SimulatedDrive:
    def __init__(self, drive_id: str = "drive-sim", clock=None, page_size: int = 50):
        self.drive_id = drive_id
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.page_size = page_size
        self._ids = (f"item-{n:05d}" for n in itertools.count(1))
        self._seq = 0
        self._oldest_token = 0
        self.items: dict[str, _Item] = {}
        self.items[ROOT_ID] = _Item(ROOT_ID, "root", None, True, modified_at=self.clock())
        self.subscribers: list = []
        self.drop_notifications = False
        self.notifications_sent = 0
        self.downloads = 0

    # -- changes ------------------------------------------------------------

    def _touch(self, item: _Item) -> None:
        self._seq += 1
        item.seq = self._seq
        item.version += 1
        item.modified_at = self.clock()

    def _notify(self) -> None:
        if self.drop_notifications:
            return
        for callback in list(self.subscribers):
            self.notifications_sent += 1
            callback(self.drive_id)

    def _children(self, parent_id: str) -> list[_Item]:
        return [i for i in self.items.values() if i.parent_id == parent_id and not i.deleted]

    def _find(self, path: str) -> _Item:
        node = self.items[ROOT_ID]
        for part in PurePosixPath(path).parts:
            node = next((c for c in self._children(node.item_id) if c.name == part), None)
            if node is None:
                raise KeyError(path)
        return node

    def path_of(self, item_id: str) -> str:
        parts, node = [], self.items[item_id]
        while node.parent_id is not None:
            parts.append(node.name)
            node = self.items[node.parent_id]
        return "/".join(reversed(parts))

    def mkdirs(self, path: str, notify: bool = True) -> str:
        node = self.items[ROOT_ID]
        for part in PurePosixPath(path).parts:
            child = next((c for c in self._children(node.item_id) if c.name == part), None)
            if child is None:
                child = _Item(next(self._ids), part, node.item_id, True)
                self.items[child.item_id] = child
                self._touch(child)
            node = child
        if notify:
            self._notify()
        return node.item_id

    def upload(self, path: str, data: bytes, notify: bool = True) -> str:
        """Add a file, or replace the content of the file already at path."""
        p = PurePosixPath(path)
        parent = self.mkdirs(str(p.parent), notify=False) if str(p.parent) != "." else ROOT_ID
        existing = next((c for c in self._children(parent) if c.name == p.name), None)
        if existing is None:
            existing = _Item(next(self._ids), p.name, parent, False)
            self.items[existing.item_id] = existing
        else:
            existing.content_version += 1
        existing.content = data
        self._touch(existing)
        if notify:
            self._notify()
        return existing.item_id

    def rename(self, path: str, new_name: str) -> str:
        item = self._find(path)
        item.name = new_name
        self._touch(item)
        self._notify()
        return item.item_id

    def move(self, path: str, new_parent_path: str) -> str:
        item = self._find(path)
        item.parent_id = self.mkdirs(new_parent_path, notify=False) if new_parent_path else ROOT_ID
        self._touch(item)
        self._notify()
        return item.item_id

    def delete(self, path: str) -> str:
        item = self._find(path)
        stack = [item]
        while stack:
            node = stack.pop()
            stack.extend(self._children(node.item_id))
            node.deleted = True
            self._touch(node)
        self._notify()
        return item.item_id

    def restore(self, item_id: str) -> None:
        """Bring an item back from the recycle bin: same ID, same place."""
        item = self.items[item_id]
        item.deleted = False
        self._touch(item)
        self._notify()

    def expire_tokens(self) -> None:
        """Every delta link handed out so far now answers 410 Gone."""
        self._oldest_token = self._seq + 1

    # -- Graph-shaped reads ---------------------------------------------------

    def to_graph(self, item: _Item) -> dict:
        obj = {"id": item.item_id, "name": item.name,
               "eTag": f'"{{{item.item_id}}},{item.version}"',
               "lastModifiedDateTime": _iso(item.modified_at)}
        if item.parent_id is not None:
            obj["parentReference"] = {"driveId": self.drive_id, "id": item.parent_id}
        if item.deleted:
            obj["deleted"] = {"state": "deleted"}
            return obj
        if item.item_id == ROOT_ID:
            obj["root"] = {}
            obj["folder"] = {"childCount": len(self._children(ROOT_ID))}
        elif item.is_folder:
            obj["folder"] = {"childCount": len(self._children(item.item_id))}
        else:
            digest = hashlib.sha1(item.content).digest()[:20]
            obj["cTag"] = f'"c:{{{item.item_id}}},{item.content_version}"'
            obj["size"] = len(item.content)
            obj["file"] = {"mimeType": "application/pdf",
                           "hashes": {"quickXorHash": base64.b64encode(digest).decode()}}
        return obj

    def _depth(self, item: _Item) -> int:
        n, node = 0, item
        while node.parent_id is not None:
            n, node = n + 1, self.items[node.parent_id]
        return n

    def delta_json(self, token: str | None) -> tuple[list[dict], str]:
        """All changes after token (all live items if None) and the new token."""
        if token is None:
            items = [i for i in self.items.values() if not i.deleted]
            items.sort(key=lambda i: (self._depth(i), i.seq))   # parents before children
        else:
            since = int(token)
            if since < self._oldest_token:
                raise DeltaExpired(token)
            items = sorted((i for i in self.items.values() if i.seq > since), key=lambda i: i.seq)
        return [self.to_graph(i) for i in items], str(self._seq)

    # -- the DriveSource interface used by the sync engine -------------------

    def delta(self, delta_link: str | None):
        token = delta_link.split(":", 1)[1] if delta_link else None
        objs, new_token = self.delta_json(token)
        pages = [objs[i:i + self.page_size] for i in range(0, len(objs), self.page_size)] or [[]]
        for n, chunk in enumerate(pages):
            last = n == len(pages) - 1
            yield DeltaPage([DriveItem.from_graph(o) for o in chunk],
                            next_link=None if last else f"page:{n + 1}",
                            delta_link=f"sim:{new_token}" if last else None)

    def download(self, item_id: str) -> bytes:
        item = self.items[item_id]
        if item.deleted or item.is_folder:
            raise KeyError(item_id)
        self.downloads += 1
        return item.content


def load_folder(drive: SimulatedDrive, folder: Path, notify: bool = False) -> int:
    """Upload every PDF under folder, keeping its relative path."""
    n = 0
    for pdf in sorted(Path(folder).rglob("*.pdf")):
        drive.upload(pdf.relative_to(folder).as_posix(), pdf.read_bytes(), notify=notify)
        n += 1
    return n


# -- Graph over HTTP ----------------------------------------------------------

class FakeGraphServer:
    """Graph's REST endpoints for one SimulatedDrive, on 127.0.0.1.

    Fault injection: queue status codes in `faults` (e.g. [429, 429]) and the
    next requests answer with them (429 and 503 carry Retry-After: 1).
    """

    def __init__(self, drive: SimulatedDrive, site_id: str = "site-sim", library: str = "Documents",
                 page_size: int = 20, token: str = "test-token"):
        self.drive, self.site_id, self.library = drive, site_id, library
        self.page_size, self.token = page_size, token
        self.faults: list[int] = []
        self.requests: list[tuple[str, str]] = []
        self.subscriptions: dict[str, dict] = {}
        self._pending: dict[str, list[dict]] = {}   # page cursor -> remaining items + delta token
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body=b"", ctype="application/json", headers=()):
                try:
                    self.send_response(code)
                    for k, v in headers:
                        self.send_header(k, v)
                    if body or code not in (204, 302):
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                except ConnectionError:   # the client gave up (WinError 10053 on Windows)
                    pass

            def _json(self, code, obj, headers=()):
                self._send(code, json.dumps(obj).encode(), headers=headers)

            def _handle(self, method):
                server.requests.append((method, self.path))
                if server.faults:
                    code = server.faults.pop(0)
                    hdrs = [("Retry-After", "1")] if code in (429, 503) else []
                    return self._json(code, {"error": {"code": str(code), "message": "injected"}}, hdrs)
                url = urlsplit(self.path)
                if url.path.endswith("/oauth2/v2.0/token"):
                    return self._json(200, {"access_token": server.token, "expires_in": 3600,
                                            "token_type": "Bearer"})
                if self.headers.get("Authorization") != f"Bearer {server.token}" \
                        and not url.path.startswith("/download/"):
                    return self._json(401, {"error": {"code": "InvalidAuthenticationToken"}})
                body = b""
                if method in ("POST", "PATCH"):
                    body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                return server.route(self, method, url, body)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PATCH(self):
                self._handle("PATCH")

            def do_DELETE(self):
                self._handle("DELETE")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def graph_url(self) -> str:
        return self.base + "/v1.0"

    def route(self, h, method, url, body):
        d = self.drive
        p = url.path
        q = parse_qs(url.query)
        if method == "GET" and p == f"/v1.0/sites/{self.site_id}/drives":
            return h._json(200, {"value": [{"id": d.drive_id, "name": self.library, "driveType": "documentLibrary"}]})
        if method == "GET" and p == f"/v1.0/drives/{d.drive_id}/root/delta":
            if "cursor" in q:
                cursor = q["cursor"][0]
                remaining = self._pending.pop(cursor, None)
                if remaining is None:
                    return h._json(400, {"error": {"code": "invalidRequest"}})
                objs, token = remaining
            else:
                try:
                    objs, token = d.delta_json(q["token"][0] if "token" in q else None)
                except DeltaExpired:
                    return h._json(410, {"error": {"code": "resyncRequired", "message": "token expired"}})
            page, rest = objs[:self.page_size], objs[self.page_size:]
            out = {"value": page}
            if rest:
                cursor = f"c{len(self._pending)}-{len(self.requests)}"
                self._pending[cursor] = (rest, token)
                out["@odata.nextLink"] = f"{self.graph_url}/drives/{d.drive_id}/root/delta?cursor={cursor}"
            else:
                out["@odata.deltaLink"] = f"{self.graph_url}/drives/{d.drive_id}/root/delta?token={token}"
            return h._json(200, out)
        prefix = f"/v1.0/drives/{d.drive_id}/items/"
        if method == "GET" and p.startswith(prefix) and p.endswith("/content"):
            item_id = p[len(prefix):-len("/content")]
            if item_id not in d.items or d.items[item_id].deleted:
                return h._json(404, {"error": {"code": "itemNotFound"}})
            return h._send(302, headers=[("Location", f"{self.base}/download/{item_id}")])
        if method == "GET" and p.startswith("/download/"):
            return h._send(200, d.download(p[len("/download/"):]), ctype="application/pdf")
        if method == "POST" and p == "/v1.0/subscriptions":
            req = json.loads(body)
            sid = f"sub-{len(self.subscriptions) + 1}"
            self.subscriptions[sid] = {**req, "id": sid}
            return h._json(201, self.subscriptions[sid])
        if p.startswith("/v1.0/subscriptions/"):
            sid = p.rsplit("/", 1)[1]
            if sid not in self.subscriptions:
                return h._json(404, {"error": {"code": "ResourceNotFound"}})
            if method == "PATCH":
                self.subscriptions[sid].update(json.loads(body))
                return h._json(200, self.subscriptions[sid])
            if method == "DELETE":
                del self.subscriptions[sid]
                return h._send(204)
        return h._json(404, {"error": {"code": "notFound", "message": p}})
