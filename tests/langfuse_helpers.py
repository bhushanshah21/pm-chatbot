"""A stand-in Langfuse for tests: the two endpoints the demo uses, on localhost.

It takes OpenTelemetry spans the way Langfuse's /api/public/otel/v1/traces
does (OTLP over HTTP, protobuf) with one project's key pair as Basic
credentials, and answers /api/public/projects for that pair. Nothing leaves
the machine.
"""

from __future__ import annotations

import base64
import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PUBLIC, SECRET, PROJECT = "pk-lf-test", "sk-lf-test", "demo-project"


class FakeLangfuse:
    def __init__(self, public: str = PUBLIC, secret: str = SECRET):
        self.auth = "Basic " + base64.b64encode(f"{public}:{secret}".encode()).decode()
        self.batches: list[bytes] = []
        self.headers: list[dict] = []

    def start(self) -> "FakeLangfuse":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def _reply(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path != "/api/public/projects":
                    return self._reply(404, {})
                if self.headers.get("Authorization") != fake.auth:
                    return self._reply(401, {"message": "Invalid credentials"})
                self._reply(200, {"data": [{"id": PROJECT, "name": "PM advisor"}]})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path != "/api/public/otel/v1/traces":
                    return self._reply(404, {})
                if self.headers.get("Authorization") != fake.auth:
                    return self._reply(401, {"message": "Invalid credentials"})
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                fake.headers.append(dict(self.headers))
                fake.batches.append(body)
                self._reply(200, {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def spans(self) -> list[dict]:
        """Every span received: name, trace and span IDs, and attributes as plain values."""
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

        out = []
        for raw in self.batches:
            req = ExportTraceServiceRequest()
            req.ParseFromString(raw)
            for rs in req.resource_spans:
                resource = {a.key: _value(a.value) for a in rs.resource.attributes}
                for ss in rs.scope_spans:
                    for s in ss.spans:
                        out.append({"name": s.name, "trace_id": s.trace_id.hex(), "span_id": s.span_id.hex(),
                                    "parent_id": s.parent_span_id.hex() or None, "resource": resource,
                                    "attributes": {a.key: _value(a.value) for a in s.attributes}})
        return out


def _value(v):
    kind = v.WhichOneof("value")
    if kind == "array_value":
        return [_value(x) for x in v.array_value.values]
    return getattr(v, kind) if kind else None
