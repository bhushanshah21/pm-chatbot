"""SharePoint sync: keep pm.documents in step with one document library.

    engine = SyncEngine(conn, source, blobs, processor=IngestProcessor(blobs))
    engine.notify(now)          # a Graph change notification came in
    engine.tick(now)            # delta query if anything is pending, then land settled files
    engine.sweep(now)           # nightly: full listing compared with what we know

What happens to each kind of change (design doc, "Failure modes"):

  added            the file waits until it has been unchanged for the settle
                   time (10 minutes), then is copied to Blob Storage, hashed
                   and landed as a new document, and stages 2 to 4 run.
  content changed  the same, as a new version that supersedes the old one.
                   The old version stays published until the new one is.
  renamed / moved  the document keeps its ID (files are keyed on the Graph
                   item ID, not the path). A published file that moved to
                   another project's folder goes back to review, so its
                   figures leave the chatbot until a person confirms the
                   project. A file not yet published is matched again.
  deleted          every version of the file is marked deleted at once, so
                   its rows and chunks leave the chatbot; the raw copy and the
                   history stay for audit.
  restored         back from the recycle bin with the same ID: landed again.
  same bytes as another live file: recorded as a duplicate, not landed.
  not a PDF        ignored.

Folders are tracked too, because Graph's delta query returns neither paths
nor the contents of a renamed folder.

The engine only decides and records; `processor` runs the stages after
landing (in Azure that is a message on the text-layout queue; here,
IngestProcessor runs stages 2 to 4, and 6 to 8 if given an extractor).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field

from pm_advisor.ingest.paths import path_evidence
from pm_advisor.ingest.store import SETTLED_METHODS
from pm_advisor.ops.logs import JsonLog, quiet
from pm_advisor.sync.graph import GraphError
from pm_advisor.sync.items import DeltaExpired, DriveItem

STAGE = "land"
STAGE_VERSION = "land/1"
MOVE_STAGE_VERSION = "sync_move/1"
DEFAULT_SETTLE = dt.timedelta(minutes=10)

# Document statuses a path change never reopens.
CLOSED = ("superseded", "rejected", "out_of_scope", "deleted")


@dataclass
class SyncReport:
    events: list[tuple[str, str | None]] = field(default_factory=list)   # (kind, path)
    landed: list[str] = field(default_factory=list)                      # document ids
    errors: list[str] = field(default_factory=list)
    delta_pages: int = 0
    delta_items: int = 0
    full_listing: bool = False

    def kinds(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for k, _ in self.events:
            out[k] = out.get(k, 0) + 1
        return out

    def merge(self, other: "SyncReport") -> "SyncReport":
        self.events += other.events
        self.landed += other.landed
        self.errors += other.errors
        self.delta_pages += other.delta_pages
        self.delta_items += other.delta_items
        self.full_listing = self.full_listing or other.full_listing
        return self


def _join(parent: str | None, name: str) -> str | None:
    if parent is None:
        return None
    return name if parent == "" else f"{parent}/{name}"


def _projects(path: str | None) -> set[str]:
    return set(path_evidence(path).project_ids) if path else set()


class SyncEngine:
    def __init__(self, conn, source, blobs, processor=None, settle: dt.timedelta = DEFAULT_SETTLE,
                 log: JsonLog | None = None, site_id: str | None = None):
        self.conn, self.source, self.blobs, self.processor = conn, source, blobs, processor
        self.drive_id = source.drive_id
        self.settle = settle
        self.log = log or quiet()
        self.conn.execute(
            "INSERT INTO ops.sync_state (drive_id, site_id) VALUES (%s, %s) ON CONFLICT (drive_id) DO NOTHING",
            (self.drive_id, site_id))

    # -- state ----------------------------------------------------------------

    def state(self) -> dict:
        cur = self.conn.execute("SELECT * FROM ops.sync_state WHERE drive_id = %s", (self.drive_id,))
        names = [c.name for c in cur.description]
        return dict(zip(names, cur.fetchone()))

    def notify(self, now: dt.datetime) -> None:
        """A change notification arrived: something in the library changed.
        Graph doesn't say what, so the next tick runs the delta query."""
        self.conn.execute(
            "UPDATE ops.sync_state SET pending_since = coalesce(pending_since, %s) WHERE drive_id = %s",
            (now, self.drive_id))

    def _record_error(self, exc: GraphError, now: dt.datetime) -> None:
        self.conn.execute(
            """UPDATE ops.sync_state SET last_error = %s, last_error_at = %s, last_error_kind = %s,
                      consecutive_failures = consecutive_failures + 1 WHERE drive_id = %s""",
            (str(exc)[:1000], now, exc.kind, self.drive_id))
        self.log("graph_error", drive_id=self.drive_id, kind=exc.kind, status=exc.status, error=str(exc)[:300])

    def _event(self, report: SyncReport, kind: str, item_id: str, now: dt.datetime, old_path=None,
               new_path=None, document_id=None, **detail) -> None:
        self.conn.execute(
            """INSERT INTO ops.sync_events (drive_id, item_id, kind, old_path, new_path, document_id, detail, at)
               VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)""",
            (self.drive_id, item_id, kind, old_path, new_path, document_id,
             json.dumps(detail) if detail else None, now))
        report.events.append((kind, new_path or old_path))
        self.log("sync_" + kind, drive_id=self.drive_id, item_id=item_id, document_id=document_id,
                 old_path=old_path, path=new_path, **detail)

    def _row(self, item_id: str) -> dict | None:
        cur = self.conn.execute("SELECT * FROM ops.source_items WHERE drive_id = %s AND item_id = %s",
                                (self.drive_id, item_id))
        row = cur.fetchone()
        return dict(zip([c.name for c in cur.description], row)) if row else None

    # -- the loop -------------------------------------------------------------

    def tick(self, now: dt.datetime, poll_every: dt.timedelta | None = None) -> SyncReport:
        """Run the delta query if a notification is pending, if there is no
        delta link yet, or if poll_every has passed; then land what has
        settled."""
        st = self.state()
        report = SyncReport()
        due = (st["pending_since"] is not None or st["delta_link"] is None
               or (poll_every is not None and (st["last_delta_at"] is None
                                               or now - st["last_delta_at"] >= poll_every)))
        if due:
            try:
                report.merge(self.delta(now))
            except GraphError as exc:
                report.errors.append(str(exc))
        report.merge(self.land_settled(now))
        return report

    def sweep(self, now: dt.datetime) -> SyncReport:
        """The nightly safety net: list the whole library and compare it with
        what we know, so a missed notification never loses a file."""
        return self.delta(now, full=True)

    def delta(self, now: dt.datetime, full: bool = False, land: bool = False) -> SyncReport:
        st = self.state()
        link = None if full else st["delta_link"]
        report = SyncReport(full_listing=link is None)
        seen: set[str] = set()
        try:
            new_link = None
            for page in self.source.delta(link):
                report.delta_pages += 1
                for item in page.items:
                    report.delta_items += 1
                    seen.add(item.item_id)
                    self.apply(item, now, report)
                new_link = page.delta_link or new_link
        except DeltaExpired:
            self.log("delta_expired", drive_id=self.drive_id)
            return report.merge(self.delta(now, full=True, land=land))
        except GraphError as exc:
            self._record_error(exc, now)
            raise
        if report.full_listing:
            self._missing_are_deleted(seen, now, report)
        self.conn.execute(
            """UPDATE ops.sync_state
               SET delta_link = coalesce(%s, delta_link), last_delta_at = %s,
                   last_full_sweep_at = CASE WHEN %s THEN %s ELSE last_full_sweep_at END,
                   pending_since = CASE WHEN pending_since <= %s THEN NULL ELSE pending_since END,
                   consecutive_failures = 0
               WHERE drive_id = %s""",
            (new_link, now, report.full_listing, now, now, self.drive_id))
        self.log("delta_done", drive_id=self.drive_id, pages=report.delta_pages, items=report.delta_items,
                 full=report.full_listing, changes=report.kinds())
        if land:
            report.merge(self.land_settled(now))
        return report

    # -- applying one item ------------------------------------------------------

    def _path_of(self, item_id: str | None) -> str | None:
        if item_id is None:
            return None
        row = self.conn.execute(
            "SELECT path FROM ops.source_items WHERE drive_id = %s AND item_id = %s AND state <> 'deleted'",
            (self.drive_id, item_id)).fetchone()
        return row[0] if row else None

    def apply(self, item: DriveItem, now: dt.datetime, report: SyncReport) -> None:
        with self.conn.transaction():
            self._apply(item, now, report)

    def _upsert(self, item: DriveItem, path: str | None, state: str, now: dt.datetime,
                changed: bool, document_id=None, keep_document: bool = True) -> None:
        self.conn.execute(
            """INSERT INTO ops.source_items (drive_id, item_id, parent_id, name, is_folder, path, size_bytes,
                                             etag, ctag, quick_xor_hash, modified_at, state, document_id,
                                             changed_at, first_seen_at, last_seen_at, deleted_at, error)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL)
               ON CONFLICT (drive_id, item_id) DO UPDATE SET
                 parent_id = EXCLUDED.parent_id, name = EXCLUDED.name, is_folder = EXCLUDED.is_folder,
                 path = EXCLUDED.path, size_bytes = EXCLUDED.size_bytes, etag = EXCLUDED.etag,
                 ctag = EXCLUDED.ctag, quick_xor_hash = EXCLUDED.quick_xor_hash,
                 modified_at = EXCLUDED.modified_at, state = EXCLUDED.state,
                 document_id = CASE WHEN %s THEN ops.source_items.document_id ELSE EXCLUDED.document_id END,
                 changed_at = CASE WHEN %s THEN EXCLUDED.changed_at ELSE ops.source_items.changed_at END,
                 last_seen_at = EXCLUDED.last_seen_at, deleted_at = NULL, error = NULL""",
            (self.drive_id, item.item_id, item.parent_id, item.name, item.is_folder, path, item.size,
             item.etag, item.ctag, item.quick_xor_hash, item.modified_at, state, document_id,
             now, now, now, keep_document, changed))

    def _apply(self, item: DriveItem, now: dt.datetime, report: SyncReport) -> None:
        row = self._row(item.item_id)
        if item.is_root:
            self._upsert(item, "", "active", now, changed=row is None)
            return
        if item.deleted:
            if row is not None and row["state"] != "deleted":
                self._delete(row, now, report)
            return
        restored = row is not None and row["state"] == "deleted"
        path = _join(self._path_of(item.parent_id), item.name)

        if item.is_folder:
            self._upsert(item, path, "active", now, changed=row is None or restored)
            if restored:
                self._event(report, "restored", item.item_id, now, new_path=path, folder=True)
            elif row is not None and row["path"] != path:
                self._event(report, "folder_renamed", item.item_id, now, old_path=row["path"], new_path=path)
                self._refresh_children(item.item_id, path, now, report)
            return

        if not item.is_pdf:
            if row is None or row["state"] != "ignored":
                if row is not None and row["document_id"] and not restored:
                    # Renamed away from .pdf: as good as gone for the chatbot.
                    self._withdraw(row, now, report, reason="renamed to a file that is not a PDF")
                self._upsert(item, path, "ignored", now, changed=True)
                self._event(report, "ignored", item.item_id, now, new_path=path)
            else:
                self._upsert(item, path, "ignored", now, changed=False)
            return

        if row is None or row["state"] == "ignored":
            self._upsert(item, path, "settling", now, changed=True)
            self._event(report, "added", item.item_id, now, new_path=path)
            return
        content_changed = (restored
                           or (item.ctag is not None and item.ctag != row["ctag"])
                           or (item.quick_xor_hash is not None and item.quick_xor_hash != row["quick_xor_hash"])
                           or (item.size is not None and item.size != row["size_bytes"]))
        moved = row["path"] != path
        if content_changed:
            self._upsert(item, path, "settling", now, changed=True)
            self._event(report, "restored" if restored else "content_changed", item.item_id, now,
                        old_path=row["path"] if moved else None, new_path=path, document_id=row["document_id"])
            if moved and row["document_id"] and not restored:
                self._path_changed(row["document_id"], row["path"], path, now, report, item.item_id,
                                   reprocess=False)
            return
        # Same content. Keep the state (active, duplicate, quarantined, settling).
        self._upsert(item, path, row["state"], now, changed=moved)
        if moved:
            same_folder = row["parent_id"] == item.parent_id
            self._event(report, "renamed" if same_folder else "moved", item.item_id, now,
                        old_path=row["path"], new_path=path, document_id=row["document_id"])
            if row["document_id"]:
                self._path_changed(row["document_id"], row["path"], path, now, report, item.item_id)

    def _refresh_children(self, folder_id: str, folder_path: str, now: dt.datetime, report: SyncReport) -> None:
        children = self.conn.execute(
            """SELECT item_id, name, is_folder, path, document_id FROM ops.source_items
               WHERE drive_id = %s AND parent_id = %s AND state <> 'deleted'""",
            (self.drive_id, folder_id)).fetchall()
        for item_id, name, is_folder, old_path, document_id in children:
            new_path = _join(folder_path, name)
            if new_path == old_path:
                continue
            self.conn.execute(
                "UPDATE ops.source_items SET path = %s, changed_at = %s WHERE drive_id = %s AND item_id = %s",
                (new_path, now, self.drive_id, item_id))
            if is_folder:
                self._refresh_children(item_id, new_path, now, report)
            else:
                self._event(report, "moved", item_id, now, old_path=old_path, new_path=new_path,
                            document_id=document_id, via="folder renamed or moved")
                if document_id:
                    self._path_changed(document_id, old_path, new_path, now, report, item_id)

    def _path_changed(self, document_id, old_path: str | None, new_path: str | None, now: dt.datetime,
                      report: SyncReport, item_id: str, reprocess: bool = True) -> None:
        doc = self.conn.execute(
            """SELECT status, match_method,
                      EXISTS (SELECT 1 FROM pm.review_actions a WHERE a.document_id = d.document_id)
               FROM pm.documents d WHERE document_id = %s""", (document_id,)).fetchone()
        if doc is None:
            return
        status, method, held = doc
        # Every version of the file follows it to its new place.
        self.conn.execute(
            """UPDATE pm.documents SET source_uri = %s
               WHERE sharepoint_drive_id = %s AND sharepoint_item_id = %s AND source_uri IS DISTINCT FROM %s""",
            (new_path, self.drive_id, item_id, new_path))
        if status in CLOSED:
            return
        project_moved = _projects(old_path) != _projects(new_path)
        decided = status == "published" or method in SETTLED_METHODS or held
        if decided:
            if project_moved:
                self._send_to_review(document_id, old_path, new_path, now, report, item_id)
            return
        if reprocess and self.processor is not None and status not in ("landed",):
            self.processor.process(self.conn, str(document_id))

    def _send_to_review(self, document_id, old_path, new_path, now, report, item_id) -> None:
        old_p, new_p = sorted(_projects(old_path)) or ["no project"], sorted(_projects(new_path)) or ["no project"]
        reason = (f"moved in SharePoint from the {', '.join(old_p)} folder to the {', '.join(new_p)} folder; "
                  "confirm which project it belongs to")
        self.conn.execute("UPDATE pm.documents SET status = 'in_review', updated_at = %s WHERE document_id = %s",
                          (now, document_id))
        self.conn.execute(
            """INSERT INTO pm.ingest_runs (document_id, stage, stage_version, input_key, started_at, finished_at,
                                           outcome, output)
               VALUES (%s, 'match', %s, %s, %s, %s, 'review', %s::jsonb)""",
            (document_id, MOVE_STAGE_VERSION, new_path or "", now, now,
             json.dumps({"document_status": "in_review", "document_reasons": [reason], "candidates": [],
                         "old_path": old_path, "new_path": new_path})))
        self.log("document_sent_to_review", drive_id=self.drive_id, item_id=item_id,
                 document_id=str(document_id), reason=reason)

    def _withdraw(self, row: dict, now: dt.datetime, report: SyncReport, reason: str) -> None:
        n = self.conn.execute(
            """UPDATE pm.documents SET status = 'deleted', deleted_at = %s, updated_at = %s
               WHERE sharepoint_drive_id = %s AND sharepoint_item_id = %s AND status <> 'deleted'""",
            (now, now, self.drive_id, row["item_id"])).rowcount
        if n:
            self.log("document_withdrawn", drive_id=self.drive_id, item_id=row["item_id"],
                     document_id=row["document_id"], versions=n, reason=reason)

    def _delete(self, row: dict, now: dt.datetime, report: SyncReport) -> None:
        stack = [row]
        while stack:
            node = stack.pop()
            if node["is_folder"]:
                cur = self.conn.execute(
                    "SELECT * FROM ops.source_items WHERE drive_id = %s AND parent_id = %s AND state <> 'deleted'",
                    (self.drive_id, node["item_id"]))
                names = [c.name for c in cur.description]
                stack.extend(dict(zip(names, r)) for r in cur.fetchall())
            self.conn.execute(
                """UPDATE ops.source_items SET state = 'deleted', deleted_at = %s, changed_at = %s
                   WHERE drive_id = %s AND item_id = %s""", (now, now, self.drive_id, node["item_id"]))
            if not node["is_folder"]:
                self._withdraw(node, now, report, reason="deleted in SharePoint")
                self._event(report, "deleted", node["item_id"], now, old_path=node["path"],
                            document_id=node["document_id"])

    def _missing_are_deleted(self, seen: set[str], now: dt.datetime, report: SyncReport) -> None:
        cur = self.conn.execute(
            "SELECT * FROM ops.source_items WHERE drive_id = %s AND state <> 'deleted' AND path <> ''",
            (self.drive_id,))
        names = [c.name for c in cur.description]
        gone = [dict(zip(names, r)) for r in cur.fetchall() if r[names.index("item_id")] not in seen]
        for row in gone:
            with self.conn.transaction():
                still = self._row(row["item_id"])
                if still and still["state"] != "deleted":
                    self._delete(still, now, report)

    # -- landing ----------------------------------------------------------------

    def settled_items(self, now: dt.datetime) -> list[dict]:
        """Files whose last change in SharePoint (lastModifiedDateTime, or when
        we first saw the change if Graph gave no time) is older than the
        settle time. A file that changes again gets a new time and waits again."""
        cutoff = now - self.settle
        cur = self.conn.execute(
            """SELECT * FROM ops.source_items
               WHERE drive_id = %s AND state = 'settling' AND coalesce(modified_at, changed_at) <= %s
               ORDER BY path""", (self.drive_id, cutoff))
        names = [c.name for c in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def land_settled(self, now: dt.datetime, limit: int | None = None) -> SyncReport:
        report = SyncReport()
        items = self.settled_items(now)
        for row in items[:limit] if limit else items:
            self.land(row, now, report)
        if report.landed and self.processor is not None:
            # A change order can land before its contract; try those again.
            self.processor.retry_pending(self.conn)
        return report

    def land(self, row: dict, now: dt.datetime, report: SyncReport) -> str | None:
        """Copy one settled file, hash it and land it. Returns its document id."""
        try:
            data = self.source.download(row["item_id"])
        except GraphError as exc:
            self._record_error(exc, now)
            self.conn.execute("UPDATE ops.source_items SET error = %s WHERE drive_id = %s AND item_id = %s",
                              (str(exc)[:500], self.drive_id, row["item_id"]))
            report.errors.append(f"{row['path']}: {exc}")
            return None
        except KeyError:
            return None       # gone since the delta; the next delta records the delete
        if row["size_bytes"] is not None and len(data) != row["size_bytes"]:
            # Still being written: wait for it to settle again.
            self.conn.execute("UPDATE ops.source_items SET changed_at = %s WHERE drive_id = %s AND item_id = %s",
                              (now, self.drive_id, row["item_id"]))
            return None
        sha = hashlib.sha256(data).hexdigest()
        process = None
        with self.conn.transaction():
            current = None
            if row["document_id"]:
                current = self.conn.execute(
                    "SELECT document_id, sha256, status, version FROM pm.documents WHERE document_id = %s",
                    (row["document_id"],)).fetchone()
            if current and current[1] == sha:
                self._set_item(row, "active", current[0])
                if current[2] == "deleted":            # restored from the recycle bin
                    self.conn.execute(
                        "UPDATE pm.documents SET status = 'landed', deleted_at = NULL, source_uri = %s "
                        "WHERE document_id = %s", (row["path"], current[0]))
                    process = (str(current[0]), None)
                    report.landed.append(str(current[0]))
                    self._event(report, "landed", row["item_id"], now, new_path=row["path"],
                                document_id=str(current[0]), sha256=sha, restored=True)
            else:
                existing = self.conn.execute(
                    """SELECT d.document_id, d.status, d.sharepoint_item_id,
                              (SELECT s.state FROM ops.source_items s
                                WHERE s.drive_id = d.sharepoint_drive_id AND s.item_id = d.sharepoint_item_id)
                       FROM pm.documents d WHERE d.sha256 = %s""", (sha,)).fetchone()
                if existing and existing[2] is not None and existing[2] != row["item_id"] \
                        and existing[1] != "deleted" and existing[3] not in (None, "deleted"):
                    self._set_item(row, "duplicate", None)
                    self._event(report, "duplicate", row["item_id"], now, new_path=row["path"],
                                document_id=str(existing[0]), sha256=sha)
                    return None
                if existing:
                    # Landed before: from the folder loader (no item ID yet), or a
                    # file that was deleted and uploaded again.
                    doc_id = existing[0]
                    reopen = existing[1] == "deleted"
                    self.conn.execute(
                        """UPDATE pm.documents SET sharepoint_item_id = %s, sharepoint_drive_id = %s,
                                  source_uri = %s, deleted_at = NULL,
                                  status = CASE WHEN status = 'deleted' THEN 'landed' ELSE status END
                           WHERE document_id = %s""", (row["item_id"], self.drive_id, row["path"], doc_id))
                    if reopen or existing[1] != "published":
                        process = (str(doc_id), None)
                else:
                    blob_uri = self.blobs.put(sha, data)
                    version = current[3] + 1 if current else 1
                    doc_id = self.conn.execute(
                        """INSERT INTO pm.documents (sha256, source_uri, sharepoint_item_id, sharepoint_drive_id,
                                                     blob_uri, size_bytes, version, supersedes_id, status)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'landed') RETURNING document_id""",
                        (sha, row["path"], row["item_id"], self.drive_id, blob_uri, len(data), version,
                         current[0] if current else None)).fetchone()[0]
                    if current and current[2] not in ("published", "deleted", "superseded"):
                        # An earlier version that never went live gives way at once.
                        self.conn.execute("UPDATE pm.documents SET status = 'superseded' WHERE document_id = %s",
                                          (current[0],))
                    process = (str(doc_id), current[1] if current else None)
                self.conn.execute(
                    """INSERT INTO pm.ingest_runs (document_id, stage, stage_version, input_key, started_at,
                                                   finished_at, outcome, output)
                       VALUES (%s, %s, %s, %s, %s, %s, 'succeeded', %s::jsonb)
                       ON CONFLICT (document_id, stage, stage_version, input_key) WHERE outcome = 'succeeded'
                       DO NOTHING""",
                    (doc_id, STAGE, STAGE_VERSION, f"{self.drive_id}/{row['item_id']}", now, now,
                     json.dumps({"drive_id": self.drive_id, "item_id": row["item_id"], "path": row["path"],
                                 "size_bytes": len(data), "quick_xor_hash": row["quick_xor_hash"]})))
                self._set_item(row, "active", doc_id)
                report.landed.append(str(doc_id))
                self._event(report, "landed", row["item_id"], now, new_path=row["path"],
                            document_id=str(doc_id), sha256=sha)
        if process and self.processor is not None:
            status = self.processor.process(self.conn, process[0], release_sha=process[1])
            if status == "quarantined":
                self._set_item(row, "quarantined", process[0])
                self._event(report, "quarantined", row["item_id"], now, new_path=row["path"],
                            document_id=process[0])
        return process[0] if process else None

    def _set_item(self, row: dict, state: str, document_id) -> None:
        self.conn.execute(
            """UPDATE ops.source_items SET state = %s, document_id = coalesce(%s, document_id), error = NULL
               WHERE drive_id = %s AND item_id = %s""", (state, document_id, self.drive_id, row["item_id"]))
