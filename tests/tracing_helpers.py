"""An in-memory span exporter for tests: no Azure connection, nothing sent anywhere.

OpenTelemetry allows one global tracer provider per process, so the first
test that asks installs it and later ones share it; memory() clears what
earlier tests left.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_exporter: InMemorySpanExporter | None = None


def memory() -> InMemorySpanExporter:
    global _exporter
    if _exporter is None:
        provider = trace.get_tracer_provider()
        if not isinstance(provider, TracerProvider):
            provider = TracerProvider()
            trace.set_tracer_provider(provider)
        _exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(_exporter))
    _exporter.clear()
    return _exporter


def tid(s) -> str:
    return format(s.context.trace_id, "032x")


def by_name(spans, name: str) -> list:
    return [s for s in spans if s.name == name]


def one(spans, name: str):
    found = by_name(spans, name)
    assert len(found) == 1, f"{name}: {len(found)} spans in {[s.name for s in spans]}"
    return found[0]


def parent_of(spans, s):
    return next((p for p in spans if s.parent is not None and p.context.span_id == s.parent.span_id), None)


def all_text(spans) -> str:
    """Every name, attribute and event of the spans, as one string to search."""
    parts = []
    for s in spans:
        parts.append(s.name)
        for k, v in (s.attributes or {}).items():
            parts.append(f"{k}={v}")
        for e in s.events:
            parts.append(e.name)
            parts += [f"{k}={v}" for k, v in (e.attributes or {}).items()]
        parts.append(s.status.description or "")
    return "\n".join(parts)
