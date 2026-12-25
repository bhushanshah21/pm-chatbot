"""Ops dashboard and alerts (build plan step 8, component 14).

    pm-advisor-ops status --dsn ...              # the dashboard as text
    pm-advisor-ops check  --dsn ...              # alert rules; one JSON line per firing alert
    pm-advisor-ops serve  --dsn ... --port 8090  # the dashboard as a web page

check exits 2 if a critical alert fires, 1 for warnings only, 0 when quiet.
Options feed rules whose inputs live outside the database:
  --dead-letters land=0,field-extract=2   counts from Service Bus
  --cert-expires 2027-06-30               the Graph certificate's expiry (from Key Vault)
  --eval-report extraction-report.json    the nightly eval's scores
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

import psycopg

from pm_advisor.ops.alerts import CRITICAL, check
from pm_advisor.ops.dashboard import render_text, snapshot
from pm_advisor.ops.logs import JsonLog


def _counts(text: str | None) -> dict[str, int]:
    out = {}
    for part in (text or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = int(v)
    return out


def _eval_scores(path: Path | None) -> dict[str, float]:
    """Rates from an eval report: any top-level or "rates" key that names a gate."""
    if not path:
        return {}
    data = json.loads(Path(path).read_text())
    rates = data.get("rates", data)
    return {k: float(v) for k, v in rates.items() if isinstance(v, (int, float))}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Ops dashboard and alerts")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("status", "check", "serve"):
        s = sub.add_parser(name)
        s.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_PIPELINE_DSN"))
        s.add_argument("--dead-letters", help="queue=count,... from Service Bus")
        s.add_argument("--no-subscription", action="store_true",
                       help="don't alert on a missing change subscription (before the webhook is live)")
        if name == "check":
            s.add_argument("--cert-expires", type=dt.date.fromisoformat)
            s.add_argument("--eval-report", type=Path)
        if name == "serve":
            s.add_argument("--host", default="127.0.0.1")
            s.add_argument("--port", type=int, default=8090)
    args = p.parse_args(argv)
    if not args.dsn:
        p.error("give --dsn or set PM_ADVISOR_PIPELINE_DSN")

    if args.cmd == "serve":
        from wsgiref.simple_server import WSGIRequestHandler, make_server

        from pm_advisor.ops.web import OpsApp

        class Quiet(WSGIRequestHandler):
            def log_message(self, *a):
                pass

        app = OpsApp(lambda: psycopg.connect(args.dsn, autocommit=True),
                     expect_subscription=not args.no_subscription)
        with make_server(args.host, args.port, app, handler_class=Quiet) as httpd:
            print(f"ops dashboard on http://{args.host}:{args.port}/", file=sys.stderr)
            httpd.serve_forever()
        return 0

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        if args.cmd == "status":
            print(render_text(snapshot(conn, dead_letters=_counts(args.dead_letters))))
            return 0
        cert = (dt.datetime.combine(args.cert_expires, dt.time(), dt.timezone.utc) if args.cert_expires else None)
        alerts = check(conn, dead_letters=_counts(args.dead_letters), cert_expires=cert,
                       eval_scores=_eval_scores(args.eval_report), expect_subscription=not args.no_subscription)
    log = JsonLog(component="ops")
    for a in alerts:
        log("alert_fired", **a.to_log())
    log("ops_check_done", alerts=len(alerts))
    if any(a.severity == CRITICAL for a in alerts):
        return 2
    return 1 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
