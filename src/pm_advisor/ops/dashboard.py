"""The ops dashboard: what the pipeline holds and where it is stuck.

    snap = snapshot(conn, now)      # pipeline login
    print(render_text(snap))

Documents by status, the backlog between stages with its age, the review
backlog in business days, failures with their errors, the last 24 hours of
stage runs (with cost), and per library: last delta, last full sweep,
subscription expiry and the last Graph error. In Azure, queue depth and
dead letters come from Service Bus metrics (infra/modules/alerts.bicep);
`dead_letters` can be passed in to show them here too.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field


@dataclass
class Snapshot:
    at: dt.datetime
    by_status: dict[str, int] = field(default_factory=dict)
    stage_backlog: list[dict] = field(default_factory=list)
    review_backlog: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    stage_runs: list[dict] = field(default_factory=list)
    libraries: list[dict] = field(default_factory=list)
    settling: int = 0
    duplicates: int = 0
    recent_events: dict[str, int] = field(default_factory=dict)
    backfill: list[dict] = field(default_factory=list)
    dead_letters: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.by_status.values())

    def to_json(self) -> dict:
        def clean(v):
            if isinstance(v, (dt.datetime, dt.date)):
                return v.isoformat()
            if isinstance(v, dict):
                return {k: clean(x) for k, x in v.items()}
            if isinstance(v, list):
                return [clean(x) for x in v]
            if hasattr(v, "is_finite"):        # Decimal
                return float(v)
            return v
        return clean({k: getattr(self, k) for k in self.__dataclass_fields__} | {"total": self.total})


def _rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    names = [c.name for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def snapshot(conn, now: dt.datetime | None = None, dead_letters: dict[str, int] | None = None) -> Snapshot:
    now = now or dt.datetime.now(dt.timezone.utc)
    snap = Snapshot(at=now, dead_letters=dict(dead_letters or {}))
    snap.by_status = {r["status"]: r["documents"] for r in _rows(conn, "SELECT * FROM ops.document_status")}
    snap.stage_backlog = _rows(conn, "SELECT * FROM ops.stage_backlog ORDER BY next_stage")
    snap.review_backlog = _rows(
        conn, """SELECT document_id::text, source_uri, status, project_id, doc_type, waiting_since,
                        ops.business_days_between(waiting_since, %s) AS business_days_waiting
                 FROM ops.review_backlog ORDER BY waiting_since""", (now,))
    snap.failures = _rows(conn, "SELECT document_id::text, source_uri, status, updated_at, stage, error "
                                "FROM ops.failures ORDER BY updated_at DESC LIMIT 50")
    snap.stage_runs = _rows(conn, "SELECT * FROM ops.stage_runs_24h ORDER BY stage, outcome")
    snap.libraries = _rows(conn, """SELECT drive_id, site_id, last_delta_at, last_full_sweep_at, pending_since,
                                           subscription_id IS NOT NULL AS subscribed, subscription_expires_at,
                                           last_error, last_error_at, last_error_kind, consecutive_failures
                                    FROM ops.sync_state ORDER BY drive_id""")
    counts = dict(conn.execute("SELECT state, count(*) FROM ops.source_items WHERE NOT is_folder GROUP BY state")
                  .fetchall())
    snap.settling, snap.duplicates = counts.get("settling", 0), counts.get("duplicate", 0)
    snap.recent_events = dict(conn.execute(
        "SELECT kind, count(*) FROM ops.sync_events WHERE at > %s - interval '24 hours' GROUP BY kind ORDER BY kind",
        (now,)).fetchall())
    snap.backfill = _rows(conn, """SELECT backfill, batch_no, files, landed, skipped, by_status, review_rate,
                                          cost_usd, stopped_reason, finished_at
                                   FROM ops.backfill_batches ORDER BY batch_id DESC LIMIT 10""")
    return snap


def _ago(now: dt.datetime, t: dt.datetime | None) -> str:
    if t is None:
        return "never"
    secs = int((now - t).total_seconds())
    if secs < 120:
        return f"{secs}s ago"
    if secs < 7200:
        return f"{secs // 60} min ago"
    if secs < 172800:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} days ago"


def render_text(s: Snapshot) -> str:
    out = [f"PM advisor pipeline, {s.at:%Y-%m-%d %H:%M} UTC", ""]
    out.append(f"Documents ({s.total}): " + (", ".join(f"{n} {k}" for k, n in sorted(s.by_status.items())) or "none"))
    out.append(f"Files waiting to settle: {s.settling}; duplicates skipped: {s.duplicates}")
    if s.stage_backlog:
        out.append("Waiting for a stage: " + ", ".join(
            f"{r['next_stage']} {r['documents']} (oldest {_ago(s.at, r['oldest'])})" for r in s.stage_backlog))
    if s.dead_letters:
        out.append("Dead letters: " + ", ".join(f"{q} {n}" for q, n in sorted(s.dead_letters.items())))
    late = [r for r in s.review_backlog if (r["business_days_waiting"] or 0) > 2]
    out.append(f"Review backlog: {len(s.review_backlog)} documents, {len(late)} older than 2 business days")
    for r in s.review_backlog[:10]:
        out.append(f"  {r['business_days_waiting']}d  {r['status']:12s} {r['source_uri']}")
    if s.failures:
        out.append(f"Failed or quarantined: {len(s.failures)}")
        for r in s.failures[:10]:
            out.append(f"  {r['status']:11s} {r['source_uri']}: {(r['error'] or '')[:120]}")
    for lib in s.libraries:
        out.append(f"Library {lib['drive_id']}: delta {_ago(s.at, lib['last_delta_at'])}, "
                   f"full sweep {_ago(s.at, lib['last_full_sweep_at'])}, "
                   f"subscription {'until ' + lib['subscription_expires_at'].strftime('%Y-%m-%d %H:%M') if lib['subscription_expires_at'] else 'none'}"
                   + (f", last Graph error {_ago(s.at, lib['last_error_at'])} ({lib['last_error_kind']})"
                      if lib["last_error_at"] else ""))
    if s.recent_events:
        out.append("Changes in the last 24 h: " + ", ".join(f"{n} {k}" for k, n in s.recent_events.items()))
    if s.stage_runs:
        cost = sum(float(r["cost_usd"] or 0) for r in s.stage_runs)
        out.append(f"Stage runs in the last 24 h: {sum(r['runs'] for r in s.stage_runs)} (cost ${cost:.2f})")
    for b in s.backfill[:3]:
        out.append(f"Backfill {b['backfill']} batch {b['batch_no']}: {b['files']} files, review rate "
                   f"{float(b['review_rate'] or 0):.0%}" + (f", stopped: {b['stopped_reason']}" if b["stopped_reason"] else ""))
    return "\n".join(out)
