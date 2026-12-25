"""The batch runner for the first load of the 1,000+ documents.

    report = run_backfill(engine, "initial", batch_size=100, max_review_rate=0.3)

1. A full listing of the library records every file (nothing lands yet).
2. Files land in batches of batch_size, in path order, at most per_minute a
   minute if given (to stay inside Graph and model quotas; Graph's 429s are
   also honored by the client).
3. After each batch, its outcome is recorded in ops.backfill_batches:
   files, statuses, review rate and model cost. If the review rate is above
   max_review_rate the run stops there, so thresholds can be tuned on the
   first batch before the review queue floods (design doc: "Run in batches of
   about 100, tune thresholds on the first batch").
4. Running it again carries on: files already landed are skipped, batch
   numbers continue, and every stage is idempotent, so a crash halfway is
   resumed by running the same command.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from collections import Counter
from dataclasses import dataclass, field

from pm_advisor.sync.engine import SyncEngine, SyncReport

REVIEW_STATUSES = ("in_review", "pending_link", "quarantined", "failed")


@dataclass
class BatchResult:
    batch_no: int
    files: int
    landed: int
    by_status: dict[str, int]
    review_rate: float
    cost_usd: float
    stopped_reason: str | None = None


@dataclass
class BackfillReport:
    listed: int = 0
    batches: list[BatchResult] = field(default_factory=list)
    stopped_reason: str | None = None
    remaining: int = 0

    def lines(self) -> list[str]:
        out = [f"library files listed: {self.listed}"]
        for b in self.batches:
            out.append(f"batch {b.batch_no}: {b.files} files, {b.landed} landed, "
                       + ", ".join(f"{n} {s}" for s, n in sorted(b.by_status.items()))
                       + f"; review rate {b.review_rate:.0%}, cost ${b.cost_usd:.2f}")
        if self.stopped_reason:
            out.append(f"stopped: {self.stopped_reason}")
        out.append(f"still to land: {self.remaining}")
        return out


def run_backfill(engine: SyncEngine, name: str, *, batch_size: int = 100, max_batches: int | None = None,
                 max_review_rate: float | None = 0.3, per_minute: float | None = None,
                 now_fn=lambda: dt.datetime.now(dt.timezone.utc), sleep=time.sleep,
                 list_first: bool = True) -> BackfillReport:
    conn = engine.conn
    report = BackfillReport()
    if list_first:
        listing = engine.delta(now_fn(), full=True)
        report.listed = conn.execute(
            "SELECT count(*) FROM ops.source_items WHERE drive_id = %s AND NOT is_folder AND state <> 'deleted'",
            (engine.drive_id,)).fetchone()[0]
        del listing
    next_no = conn.execute("SELECT coalesce(max(batch_no), 0) + 1 FROM ops.backfill_batches WHERE backfill = %s",
                           (name,)).fetchone()[0]
    gap = 60.0 / per_minute if per_minute else 0.0
    attempted: set[str] = set()      # a file that fails to land is retried on the next run, not in a loop
    while max_batches is None or len(report.batches) < max_batches:
        # A backfill lands what is already in the library, so the settle time
        # is measured from each file's last change, as in normal running.
        todo = [r for r in engine.settled_items(now_fn()) if r["item_id"] not in attempted][:batch_size]
        if not todo:
            break
        batch_id = conn.execute(
            "INSERT INTO ops.backfill_batches (backfill, batch_no, files) VALUES (%s, %s, %s) RETURNING batch_id",
            (name, next_no, len(todo))).fetchone()[0]
        sync = SyncReport()
        doc_ids = []
        for row in todo:
            attempted.add(row["item_id"])
            started = time.monotonic()
            doc_id = engine.land(row, now_fn(), sync)
            if doc_id:
                doc_ids.append(doc_id)
            if gap:
                sleep(max(0.0, gap - (time.monotonic() - started)))
        if engine.processor is not None:
            engine.processor.retry_pending(conn)
        statuses = Counter(r[0] for r in conn.execute(
            "SELECT status FROM pm.documents WHERE document_id = ANY(%s::uuid[])", (doc_ids,)))
        for kind in ("duplicate",):
            if sync.kinds().get(kind):
                statuses[kind] = sync.kinds()[kind]
        cost = float(conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM pm.ingest_runs WHERE document_id = ANY(%s::uuid[])",
            (doc_ids,)).fetchone()[0])
        review = sum(statuses.get(s, 0) for s in REVIEW_STATUSES)
        rate = review / len(doc_ids) if doc_ids else 0.0
        stopped = None
        if max_review_rate is not None and doc_ids and rate > max_review_rate:
            stopped = (f"review rate {rate:.0%} is above {max_review_rate:.0%}; check the review queue and "
                       "tune before the next batch")
        conn.execute(
            """UPDATE ops.backfill_batches SET finished_at = now(), landed = %s, skipped = %s, by_status = %s::jsonb,
                      review_rate = %s, cost_usd = %s, stopped_reason = %s WHERE batch_id = %s""",
            (len(doc_ids), len(todo) - len(doc_ids), json.dumps(dict(statuses)), round(rate, 4), cost, stopped,
             batch_id))
        engine.log("backfill_batch", backfill=name, batch_no=next_no, files=len(todo), landed=len(doc_ids),
                   by_status=dict(statuses), review_rate=round(rate, 4), cost_usd=cost, stopped=stopped)
        report.batches.append(BatchResult(next_no, len(todo), len(doc_ids), dict(statuses), rate, cost, stopped))
        next_no += 1
        if stopped:
            report.stopped_reason = stopped
            break
    report.remaining = len(engine.settled_items(now_fn()))
    return report
