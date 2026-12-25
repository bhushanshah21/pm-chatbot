"""The ops dashboard as a web page (GET /) and JSON (GET /status.json).

Server-rendered, no JavaScript, refreshes every 60 seconds. It shows file
paths and errors, not document contents, and is meant to sit behind the
platform's sign-in (Container Apps authentication) like the review screen.
"""

from __future__ import annotations

import datetime as dt
import html
import json

from pm_advisor.ops.alerts import check
from pm_advisor.ops.dashboard import Snapshot, _ago, snapshot


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


CSS = """
body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1d2433;max-width:1100px}
h1{font-size:20px;margin:0 0 4px} h2{font-size:15px;margin:22px 0 6px}
.muted{color:#5b6578} table{border-collapse:collapse;width:100%} td,th{padding:4px 8px;border-bottom:1px solid #e3e6eb;text-align:left;vertical-align:top}
th{font-weight:600;color:#5b6578} .tiles{display:flex;gap:10px;flex-wrap:wrap}
.tile{border:1px solid #e3e6eb;border-radius:8px;padding:8px 12px;min-width:110px}
.tile b{display:block;font-size:20px} .alert{border-left:4px solid #c9821b;padding:6px 10px;margin:6px 0;background:#fdf6ea}
.alert.critical{border-color:#c0392b;background:#fbeceb} .ok{color:#1e7f4f}
"""


def render_html(s: Snapshot, alerts) -> str:
    tiles = "".join(f'<div class="tile"><b>{n}</b>{esc(k)}</div>' for k, n in sorted(s.by_status.items()))
    tiles += f'<div class="tile"><b>{s.settling}</b>waiting to settle</div>'
    alert_html = "".join(
        f'<div class="alert {esc(a.severity)}"><b>{esc(a.name)}</b>: {esc(a.message)}</div>' for a in alerts
    ) or '<p class="ok">No alerts.</p>'
    backlog = "".join(f"<tr><td>{esc(r['next_stage'])}</td><td>{r['documents']}</td><td>{esc(_ago(s.at, r['oldest']))}</td></tr>"
                      for r in s.stage_backlog) or '<tr><td colspan="3" class="muted">Nothing waiting.</td></tr>'
    review = "".join(f"<tr><td>{r['business_days_waiting']}</td><td>{esc(r['status'])}</td><td>{esc(r['project_id'] or '')}</td>"
                     f"<td>{esc(r['source_uri'])}</td></tr>" for r in s.review_backlog[:50]) \
        or '<tr><td colspan="4" class="muted">Queue is empty.</td></tr>'
    fails = "".join(f"<tr><td>{esc(r['status'])}</td><td>{esc(r['source_uri'])}</td><td>{esc((r['error'] or '')[:200])}</td></tr>"
                    for r in s.failures) or '<tr><td colspan="3" class="muted">None.</td></tr>'
    libs = "".join(
        f"<tr><td>{esc(lib['drive_id'])}</td><td>{esc(_ago(s.at, lib['last_delta_at']))}</td>"
        f"<td>{esc(_ago(s.at, lib['last_full_sweep_at']))}</td>"
        f"<td>{esc(lib['subscription_expires_at'].strftime('%Y-%m-%d %H:%M') if lib['subscription_expires_at'] else 'none')}</td>"
        f"<td>{esc((lib['last_error_kind'] or '') + ' ' + _ago(s.at, lib['last_error_at']) if lib['last_error_at'] else '')}</td></tr>"
        for lib in s.libraries) or '<tr><td colspan="5" class="muted">No library connected yet.</td></tr>'
    events = ", ".join(f"{n} {esc(k)}" for k, n in s.recent_events.items()) or "none"
    runs = "".join(f"<tr><td>{esc(r['stage'])}</td><td>{esc(r['outcome'])}</td><td>{r['runs']}</td>"
                   f"<td>${float(r['cost_usd'] or 0):.2f}</td><td>{float(r['avg_seconds'] or 0):.1f}s</td></tr>"
                   for r in s.stage_runs) or '<tr><td colspan="5" class="muted">No runs.</td></tr>'
    dl = ", ".join(f"{esc(q)} {n}" for q, n in sorted(s.dead_letters.items())) or "not read here (see Service Bus alerts)"
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="60">
<title>PM advisor pipeline</title><style>{CSS}</style></head><body>
<h1>PM advisor pipeline</h1><p class="muted">As of {s.at:%Y-%m-%d %H:%M} UTC · {s.total} documents</p>
<h2>Alerts</h2>{alert_html}
<h2>Documents by status</h2><div class="tiles">{tiles}</div>
<h2>Waiting for a stage</h2><table><tr><th>Next stage</th><th>Documents</th><th>Oldest</th></tr>{backlog}</table>
<p class="muted">Dead letters: {dl}</p>
<h2>Review backlog ({len(s.review_backlog)})</h2><table><tr><th>Business days</th><th>Status</th><th>Project</th><th>File</th></tr>{review}</table>
<h2>Failed or unreadable</h2><table><tr><th>Status</th><th>File</th><th>Error</th></tr>{fails}</table>
<h2>SharePoint sync</h2><table><tr><th>Library</th><th>Last delta</th><th>Last full sweep</th><th>Subscription until</th><th>Last Graph error</th></tr>{libs}</table>
<p class="muted">Changes in the last 24 hours: {events}</p>
<h2>Stage runs, last 24 hours</h2><table><tr><th>Stage</th><th>Outcome</th><th>Runs</th><th>Cost</th><th>Average</th></tr>{runs}</table>
</body></html>"""


class OpsApp:
    def __init__(self, connect, now_fn=lambda: dt.datetime.now(dt.timezone.utc), expect_subscription=True):
        self.connect, self.now_fn, self.expect_subscription = connect, now_fn, expect_subscription

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/")
        if environ.get("REQUEST_METHOD") != "GET" or path not in ("/", "/status.json"):
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        with self.connect() as conn:
            now = self.now_fn()
            snap = snapshot(conn, now)
            alerts = check(conn, now, expect_subscription=self.expect_subscription)
        if path == "/status.json":
            body = json.dumps({**snap.to_json(), "alerts": [a.to_log() for a in alerts]}, default=str).encode()
            ctype = "application/json"
        else:
            body, ctype = render_html(snap, alerts).encode(), "text/html; charset=utf-8"
        start_response("200 OK", [("Content-Type", ctype), ("Content-Length", str(len(body))),
                                  ("Cache-Control", "no-store")])
        return [body]
