"""Tracing: one trace per chatbot question, from the chat page to each Claude call.

    setup_tracing("pm-advisor-web")        # once at start-up; reads PM_ADVISOR_TRACE

A question asked on the chat page becomes one trace:

    POST /                         the page request (who asked, outcome, number of sources)
      access.allowed               the project list: cached, fetched or saved, its age
        simplifier GET <endpoint>  each call to Simplifier, with its HTTP outcome
      chat.ask                     the question: status, rounds, repairs, tokens, cost
        claude.create              each Messages API call: model, tokens, cost, stop reason
        tool <name>                each database tool: rows cited, projects touched, errors
        chat.check_answer          the number and citation check

Opening a cited PDF is its own trace (GET /doc/{id}, with access.can_open).
Every span carries timing; the trace ID also goes on the log lines written
inside it (stdlib logging as trace=..., JsonLog as "trace_id"), so a log
search on one ID finds the question's whole story.

Question text, answers, tool arguments and document text are never put on a
span, as in the logs. Logins are, as they are in the logs.

Where spans go (PM_ADVISOR_TRACE or setup_tracing(mode=...)):

  auto   (default) Application Insights when APPLICATIONINSIGHTS_CONNECTION_STRING
         is set, otherwise nowhere
  azure  Application Insights. The resource has local auth turned off, so the
         exporter signs in as the app's managed identity (AZURE_CLIENT_ID), which
         needs Monitoring Metrics Publisher on it (infra/modules/monitoring.bicep).
         Needs the "azure" extra: pip install -e ".[azure]"
  langfuse
         Langfuse, over OpenTelemetry (OTLP over HTTP) to
         <LANGFUSE_BASE_URL>/api/public/otel/v1/traces, signed in with the
         project's LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY. LANGFUSE_BASE_URL
         (or LANGFUSE_HOST) defaults to http://localhost:3000, a local Langfuse.
         Each Claude call shows there as a generation with its model, tokens and
         cost; the question and answer text are not sent, as everywhere else.
         Needs the "langfuse" extra (also in "dev").
  log    one JSON line per finished span on stdout, the shape of ops.logs.JsonLog
         (a laptop, or Log Analytics without Application Insights). Needs the
         "tracing" extra.
  off    nothing; the spans cost almost nothing (OpenTelemetry's no-op API)

The code only uses the OpenTelemetry API, so with tracing off nothing else
is imported. Tests install an in-memory exporter (tests/test_tracing.py).
"""

from __future__ import annotations

import atexit
import base64
import datetime as dt
import json
import logging
import os
import sys
from contextlib import contextmanager

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

__all__ = ["SpanKind", "Status", "StatusCode", "add_trace_ids_to_logs", "clean", "current_span", "current_trace_id",
           "fail", "server_span", "set_attributes", "setup_tracing", "span", "span_record", "tracer"]

TRACER_NAME = "pm_advisor"
MODES = ("auto", "azure", "langfuse", "log", "off")
LANGFUSE_LOCAL = "http://localhost:3000"
EXTRA = {"azure": "azure", "langfuse": "langfuse"}

_configured: dict = {}


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER_NAME)


def current_span():
    return trace.get_current_span()


def current_trace_id() -> str | None:
    """The 32-hex-digit ID of the trace in progress, or None outside one."""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


@contextmanager
def span(name: str, kind: SpanKind = SpanKind.INTERNAL, **attributes):
    """A span as the current one; an exception marks it as an error and goes on."""
    with tracer().start_as_current_span(name, kind=kind, attributes=clean(attributes),
                                        record_exception=False, set_status_on_exception=False) as s:
        try:
            yield s
        except BaseException as exc:
            fail(s, exc)
            raise


def fail(s, exc: BaseException) -> None:
    """Mark a span as failed with the exception's type only: messages can carry
    a login or a document's words, and the stack trace is in the error log."""
    s.set_attribute("error.type", type(exc).__name__)
    s.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def clean(attributes: dict) -> dict:
    """Drop None values and turn anything OpenTelemetry can't hold into text."""
    out = {}
    for k, v in attributes.items():
        if v is None:
            continue
        if isinstance(v, (str, bool, int, float)):
            out[k] = v
        elif isinstance(v, (list, tuple, set, frozenset)):
            items = [x for x in v if x is not None]
            out[k] = [x if isinstance(x, (str, bool, int, float)) else str(x) for x in items]
            if len({type(x) for x in out[k]}) > 1:
                out[k] = [str(x) for x in out[k]]
        else:
            out[k] = str(v)
    return out


def set_attributes(s, **attributes) -> None:
    s.set_attributes(clean(attributes))


@contextmanager
def server_span(environ: dict, name: str, route: str | None = None, **attributes):
    """The span for one incoming request, joining the caller's trace when the
    request carries a W3C traceparent header (Container Apps ingress, a front door)."""
    carrier = {}
    for header in ("traceparent", "tracestate"):
        value = environ.get("HTTP_" + header.upper())
        if value:
            carrier[header] = value
    token = otel_context.attach(propagate.extract(carrier)) if carrier else None
    try:
        with span(name, kind=SpanKind.SERVER, **{"http.request.method": environ.get("REQUEST_METHOD", "GET"),
                                                 "http.route": route, **attributes}) as s:
            yield s
    finally:
        if token is not None:
            otel_context.detach(token)


# -- log correlation ---------------------------------------------------------------

_old_factory = None


def add_trace_ids_to_logs() -> None:
    """Every stdlib log record gets record.trace_id ("-" outside a trace), so a
    format with trace=%(trace_id)s ties a log line to its question."""
    global _old_factory
    if _old_factory is not None:
        return
    _old_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = _old_factory(*args, **kwargs)
        if not hasattr(record, "trace_id"):
            record.trace_id = current_trace_id() or "-"
        return record

    logging.setLogRecordFactory(factory)


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s trace=%(trace_id)s %(message)s"


# -- set-up -------------------------------------------------------------------------

def setup_tracing(service_name: str, mode: str | None = None, env=None, stream=None):
    """Install a tracer provider for this process (once). Returns the provider,
    or None when tracing is off."""
    env = os.environ if env is None else env
    mode = (mode or env.get("PM_ADVISOR_TRACE") or "auto").strip().lower()
    if mode not in MODES:
        raise SystemExit(f"PM_ADVISOR_TRACE must be one of {', '.join(MODES)}, not {mode!r}")
    add_trace_ids_to_logs()
    connection = env.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if mode == "auto":
        mode = "azure" if connection else "off"
    if mode == "off":
        return None
    if _configured:
        return _configured["provider"]
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        raise SystemExit(f"PM_ADVISOR_TRACE={mode} needs the OpenTelemetry SDK: "
                         f"pip install -e \".[{EXTRA.get(mode, 'tracing')}]\"") from None
    resource = Resource.create({"service.name": service_name, "service.namespace": "pm-advisor",
                                "deployment.environment": env.get("PM_ADVISOR_ENVIRONMENT", "dev")})
    provider = TracerProvider(resource=resource)
    if mode == "azure":
        if not connection:
            raise SystemExit("PM_ADVISOR_TRACE=azure needs APPLICATIONINSIGHTS_CONNECTION_STRING "
                             "(the appInsightsConnectionString output of infra/main.bicep)")
        provider.add_span_processor(BatchSpanProcessor(_azure_exporter(connection, env)))
    elif mode == "langfuse":
        provider.add_span_processor(BatchSpanProcessor(langfuse_exporter(env)))
    else:
        provider.add_span_processor(BatchSpanProcessor(JsonLineSpanExporter(stream)))
    trace.set_tracer_provider(provider)
    _configured["provider"] = provider
    atexit.register(provider.shutdown)
    return provider


def langfuse_base_url(env=None) -> str:
    env = os.environ if env is None else env
    return (env.get("LANGFUSE_BASE_URL") or env.get("LANGFUSE_HOST") or LANGFUSE_LOCAL).strip().rstrip("/")


def langfuse_auth(env=None) -> str:
    """The Basic credentials Langfuse takes for a project's key pair."""
    env = os.environ if env is None else env
    public, secret = env.get("LANGFUSE_PUBLIC_KEY", "").strip(), env.get("LANGFUSE_SECRET_KEY", "").strip()
    if not (public and secret):
        raise SystemExit("PM_ADVISOR_TRACE=langfuse needs LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY, the "
                         "project's API keys (Langfuse: Settings, API Keys)")
    return "Basic " + base64.b64encode(f"{public}:{secret}".encode()).decode()


def langfuse_exporter(env=None):
    """Spans to Langfuse's OpenTelemetry endpoint. The x-langfuse-ingestion-version
    header asks a current Langfuse to show them at once rather than within minutes."""
    env = os.environ if env is None else env
    auth = langfuse_auth(env)
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError:
        raise SystemExit('PM_ADVISOR_TRACE=langfuse needs the OTLP exporter: pip install -e ".[langfuse]"') from None
    return OTLPSpanExporter(endpoint=f"{langfuse_base_url(env)}/api/public/otel/v1/traces", timeout=10,
                            headers={"Authorization": auth, "x-langfuse-ingestion-version": "4"})


def _azure_exporter(connection: str, env):
    try:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
        from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
    except ImportError:
        raise SystemExit('PM_ADVISOR_TRACE=azure needs the Azure exporter: pip install -e ".[azure]"') from None
    if env.get("IDENTITY_ENDPOINT") or env.get("MSI_ENDPOINT"):
        # Container Apps: the user-assigned identity named by AZURE_CLIENT_ID.
        credential = ManagedIdentityCredential(client_id=env.get("AZURE_CLIENT_ID") or None)
    else:
        credential = DefaultAzureCredential()    # a laptop signed in with az login
    return AzureMonitorTraceExporter(connection_string=connection, credential=credential)


class JsonLineSpanExporter:
    """Finished spans as JSON lines, in the shape of ops.logs.JsonLog
    ({"ts", "component": "trace", "event": "span", ...})."""

    def __init__(self, stream=None):
        self.stream = stream

    def export(self, spans):
        from opentelemetry.sdk.trace.export import SpanExportResult
        out = self.stream if self.stream is not None else sys.stdout
        for s in spans:
            print(json.dumps(span_record(s), default=str), file=out, flush=True)
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def span_record(s) -> dict:
    ctx = s.get_span_context()
    rec = {"ts": dt.datetime.fromtimestamp(s.start_time / 1e9, dt.timezone.utc).isoformat(timespec="milliseconds"),
           "component": "trace", "event": "span", "name": s.name,
           "trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x"),
           "parent_id": format(s.parent.span_id, "016x") if s.parent else None,
           "duration_ms": round((s.end_time - s.start_time) / 1e6, 1),
           "status": s.status.status_code.name.lower()}
    rec.update(dict(s.attributes or {}))
    return {k: (list(v) if isinstance(v, tuple) else v) for k, v in rec.items() if v is not None}
