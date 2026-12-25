"""Alert rules from the design doc, checked against the database.

    alerts = check(conn, now, dead_letters={"field-extract": 2}, cert_expires=..., eval_report=...)
    for a in alerts: log(**a.to_log())

Each firing alert is logged as one JSON line with an "alert" key; the
scheduled query rule in infra/modules/alerts.bicep turns those lines into
notifications. Dead letters and Service Bus queue age are also alerted on
directly from Service Bus metrics there, so they still fire if this check
itself stops running (the "ops check stale" rule covers that too).

Rules (design doc, Observability and Failure modes):
  dead_letters        a dead-letter queue is not empty (from Service Bus)
  failed_documents    documents failed or quarantined in the last 24 hours
  review_backlog      a document has waited in review more than 2 business days
  stage_stuck         a document has waited for its next stage over 2 hours
  graph_auth          Graph answered 401 or 403 (certificate or access grant)
  graph_errors        3 or more Graph failures in a row
  graph_cert_expiry   the Graph certificate expires within 30 days
  subscription        no change subscription, or it lapses within 12 hours
  sweep_overdue       no full sweep for 26 hours (the nightly safety net)
  settle_stuck        a file has waited to land for over an hour past the settle time
  eval_drop           a nightly eval score is below its release gate
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from pm_advisor.evals.scoring import GATES

CRITICAL, WARNING = "critical", "warning"
REVIEW_BUSINESS_DAYS = 2
STAGE_STUCK = dt.timedelta(hours=2)
SWEEP_OVERDUE = dt.timedelta(hours=26)
SUBSCRIPTION_MARGIN = dt.timedelta(hours=12)
CERT_WARNING = dt.timedelta(days=30)
GRAPH_FAILURES = 3

# Floors for the nightly eval: the release gates in evals/scoring.py, keyed
# the same way (field_accuracy_amounts_ids, retrieval_recall_at_5, ...).
EVAL_FLOORS = {k: v for k, v in GATES.items() if k != "access_leaks"}


@dataclass
class Alert:
    name: str
    severity: str
    message: str
    count: int = 1
    detail: dict = field(default_factory=dict)

    def to_log(self) -> dict:
        return {"alert": self.name, "severity": self.severity, "message": self.message,
                "count": self.count, **({"detail": self.detail} if self.detail else {})}


def check(conn, now: dt.datetime | None = None, *, dead_letters: dict[str, int] | None = None,
          cert_expires: dt.datetime | None = None, eval_scores: dict[str, float] | None = None,
          eval_floors: dict[str, float] | None = None, settle: dt.timedelta = dt.timedelta(minutes=10),
          expect_subscription: bool = True) -> list[Alert]:
    now = now or dt.datetime.now(dt.timezone.utc)
    alerts: list[Alert] = []

    dl = {q: n for q, n in (dead_letters or {}).items() if n}
    if dl:
        alerts.append(Alert("dead_letters", CRITICAL,
                            "Messages in dead-letter queues: " + ", ".join(f"{q} {n}" for q, n in sorted(dl.items())),
                            sum(dl.values()), {"queues": dl}))

    failed = conn.execute(
        """SELECT count(*), array_agg(source_uri ORDER BY updated_at DESC) FROM pm.documents
           WHERE status IN ('failed', 'quarantined') AND updated_at > %s - interval '24 hours'""",
        (now,)).fetchone()
    if failed[0]:
        alerts.append(Alert("failed_documents", WARNING,
                            f"{failed[0]} documents failed or could not be read in the last 24 hours",
                            failed[0], {"files": failed[1][:10]}))

    late = conn.execute(
        """SELECT count(*), min(waiting_since) FROM ops.review_backlog
           WHERE ops.business_days_between(waiting_since, %s) > %s""", (now, REVIEW_BUSINESS_DAYS)).fetchone()
    if late[0]:
        alerts.append(Alert("review_backlog", WARNING,
                            f"{late[0]} documents have waited in review more than {REVIEW_BUSINESS_DAYS} business days",
                            late[0], {"oldest": late[1].isoformat()}))

    stuck = conn.execute("SELECT next_stage, documents, oldest FROM ops.stage_backlog WHERE oldest < %s",
                         (now - STAGE_STUCK,)).fetchall()
    for stage, n, oldest in stuck:
        alerts.append(Alert("stage_stuck", WARNING,
                            f"{n} documents waiting for {stage}, the oldest since {oldest:%Y-%m-%d %H:%M} UTC",
                            n, {"stage": stage}))

    for (drive_id, last_sweep, sub_id, sub_expires, err, err_at, kind, failures) in conn.execute(
            """SELECT drive_id, last_full_sweep_at, subscription_id, subscription_expires_at, last_error,
                      last_error_at, last_error_kind, consecutive_failures FROM ops.sync_state"""):
        if kind == "auth" and failures > 0:
            alerts.append(Alert("graph_auth", CRITICAL,
                                "SharePoint refused the pipeline's access; check the Graph certificate or the "
                                "site permission. New files are not being picked up.", 1,
                                {"drive_id": drive_id, "error": (err or "")[:300]}))
        elif failures >= GRAPH_FAILURES:
            alerts.append(Alert("graph_errors", WARNING, f"{failures} Graph failures in a row ({kind})",
                                failures, {"drive_id": drive_id, "error": (err or "")[:300]}))
        if last_sweep is None or now - last_sweep > SWEEP_OVERDUE:
            alerts.append(Alert("sweep_overdue", WARNING,
                                "The nightly full sweep of the library has not run for over 26 hours"
                                if last_sweep else "The library has never had a full sweep",
                                1, {"drive_id": drive_id}))
        if expect_subscription and (not sub_id or not sub_expires or sub_expires - now < SUBSCRIPTION_MARGIN):
            alerts.append(Alert("subscription", WARNING,
                                "No change subscription on the library; changes wait for the next sweep"
                                if not sub_id else "The change subscription lapses within 12 hours",
                                1, {"drive_id": drive_id}))

    stuck_files = conn.execute(
        """SELECT count(*) FROM ops.source_items WHERE state = 'settling'
           AND coalesce(modified_at, changed_at) < %s""", (now - settle - dt.timedelta(hours=1),)).fetchone()[0]
    if stuck_files:
        alerts.append(Alert("settle_stuck", WARNING,
                            f"{stuck_files} files have waited to land for over an hour past the settle time",
                            stuck_files))

    if cert_expires is not None and cert_expires - now < CERT_WARNING:
        days = max(0, (cert_expires - now).days)
        alerts.append(Alert("graph_cert_expiry", CRITICAL if days < 7 else WARNING,
                            f"The Graph certificate expires in {days} days", 1,
                            {"expires": cert_expires.isoformat()}))

    floors = {**EVAL_FLOORS, **(eval_floors or {})}
    for metric, value in (eval_scores or {}).items():
        floor = floors.get(metric)
        if floor is not None and value < floor:
            alerts.append(Alert("eval_drop", CRITICAL if "amounts_ids" in metric or metric == "project_match" else WARNING,
                                f"Nightly eval {metric} is {value:.1%}, below its floor of {floor:.0%}",
                                1, {"metric": metric, "value": value, "floor": floor}))
    return alerts
