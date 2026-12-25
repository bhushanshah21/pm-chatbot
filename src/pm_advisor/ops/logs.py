"""Structured logs: one JSON object per line on stdout.

In Azure Container Apps stdout goes to Log Analytics (ContainerAppConsoleLogs),
where one document's whole history is one search on its document_id, and the
alert rules in infra/modules/alerts.bicep look for lines with an "alert" key.
A line written inside a trace (ops.tracing) carries its "trace_id".
"""

from __future__ import annotations

import datetime as dt
import json
import sys

from opentelemetry import trace


class JsonLog:
    def __init__(self, stream=None, component: str = "pm-advisor", enabled: bool = True):
        self.stream = stream if stream is not None else sys.stdout
        self.component, self.enabled = component, enabled
        self.lines: list[dict] = []          # kept for tests and the CLI summary

    def __call__(self, event: str, **fields) -> dict:
        rec = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
               "component": self.component, "event": event}
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            rec["trace_id"] = format(ctx.trace_id, "032x")
        rec.update({k: (str(v) if isinstance(v, (dt.datetime, dt.date)) else v)
                    for k, v in fields.items() if v is not None})
        self.lines.append(rec)
        if self.enabled:
            print(json.dumps(rec, default=str), file=self.stream, flush=True)
        return rec


def quiet() -> JsonLog:
    return JsonLog(enabled=False)
