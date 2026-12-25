"""SharePoint sync (build plan step 8).

    # Against SharePoint (needs the Graph app registration; see infra/README.md)
    pm-advisor-sync run       --dsn ... --site-id SITE --library "Project PDFs" --blob-dir /data/raw
    pm-advisor-sync sweep     --dsn ... --site-id SITE --library "Project PDFs" --blob-dir /data/raw
    pm-advisor-sync subscribe --dsn ... --site-id SITE --library "Project PDFs" --notification-url https://.../graph
    pm-advisor-sync webhook   --dsn ... --port 8080
    pm-advisor-sync backfill  --dsn ... --site-id SITE --library "Project PDFs" --blob-dir /data/raw --name initial

    # A simulated library holding the 39 sample PDFs, on an empty test database:
    # backfill, then a file added, renamed, moved to another project, deleted
    pm-advisor-sync simulate --dsn postgresql://<pipeline login>@localhost/pm_advisor_test

Graph sign-in comes from the environment: the managed identity in Azure
(IDENTITY_ENDPOINT, IDENTITY_HEADER, AZURE_CLIENT_ID), or an app
registration with GRAPH_TENANT_ID, GRAPH_CLIENT_ID and GRAPH_CLIENT_SECRET.
The webhook's clientState secret is read from PM_ADVISOR_GRAPH_CLIENT_STATE.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import tempfile
import time
from pathlib import Path

import psycopg

from pm_advisor.ops.logs import JsonLog
from pm_advisor.sync.blobs import LocalBlobStore
from pm_advisor.sync.engine import DEFAULT_SETTLE, SyncEngine
from pm_advisor.sync.process import IngestProcessor

REPO = Path(__file__).resolve().parents[3]
SAMPLE_DIR = REPO / "testdata" / "sample-pdfs"
FIXTURES = REPO / "testdata" / "extraction-fixtures"


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def graph_client(args):
    from pm_advisor.sync.graph import ClientSecretToken, GraphClient, ManagedIdentityToken
    if os.environ.get("GRAPH_CLIENT_SECRET"):
        token = ClientSecretToken(os.environ["GRAPH_TENANT_ID"], os.environ["GRAPH_CLIENT_ID"],
                                  os.environ["GRAPH_CLIENT_SECRET"])
    else:
        token = ManagedIdentityToken()
    return GraphClient(token, base_url=args.graph_url)


def graph_source(args):
    from pm_advisor.sync.graph import GraphDrive
    client = graph_client(args)
    drive_id = args.drive_id or client.drive_id(args.site_id, args.library)
    return client, GraphDrive(client, drive_id)


def blob_store(args):
    if args.blob_account:
        from pm_advisor.sync.blobs import AzureBlobStore
        from pm_advisor.sync.graph import ManagedIdentityToken
        return AzureBlobStore(args.blob_account, args.blob_container,
                              ManagedIdentityToken(resource="https://storage.azure.com"))
    if not args.blob_dir:
        sys.exit("give --blob-dir or --blob-account")
    return LocalBlobStore(args.blob_dir)


def _engine(conn, source, blobs, args, log):
    extractor = None
    if getattr(args, "fixtures", None):
        from pm_advisor.extract.client import FixtureExtractor
        extractor = FixtureExtractor(args.fixtures)
    return SyncEngine(conn, source, blobs, IngestProcessor(blobs, extractor),
                      settle=dt.timedelta(minutes=args.settle_minutes), log=log,
                      site_id=getattr(args, "site_id", None))


def cmd_run(args) -> int:
    log = JsonLog(component="sync")
    _, source = graph_source(args)
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        engine = _engine(conn, source, blob_store(args), args, log)
        while True:
            report = engine.tick(utcnow(), poll_every=dt.timedelta(minutes=args.poll_minutes))
            if report.errors:
                for e in report.errors:
                    log("sync_error", error=e)
            if args.once:
                return 1 if report.errors else 0
            time.sleep(args.interval)


def cmd_sweep(args) -> int:
    log = JsonLog(component="sync")
    _, source = graph_source(args)
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        engine = _engine(conn, source, blob_store(args), args, log)
        report = engine.sweep(utcnow())
        report.merge(engine.land_settled(utcnow()))
        log("sweep_done", changes=report.kinds(), landed=len(report.landed))
    return 0


def cmd_subscribe(args) -> int:
    from pm_advisor.sync.webhook import keep_subscription
    state = os.environ.get("PM_ADVISOR_GRAPH_CLIENT_STATE")
    if not state:
        sys.exit("set PM_ADVISOR_GRAPH_CLIENT_STATE (a random secret, also given to the webhook)")
    client, source = graph_source(args)
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO ops.sync_state (drive_id, site_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                     (source.drive_id, args.site_id))
        action = keep_subscription(conn, client, source.drive_id, args.notification_url, state, utcnow(),
                                   lifecycle_url=args.notification_url.rstrip("/") + "/lifecycle")
    JsonLog(component="sync")("subscription", drive_id=source.drive_id, action=action)
    return 0


def cmd_webhook(args) -> int:
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    from pm_advisor.sync.webhook import NotificationApp, mark_pending
    state = os.environ.get("PM_ADVISOR_GRAPH_CLIENT_STATE")
    if not state:
        sys.exit("set PM_ADVISOR_GRAPH_CLIENT_STATE")

    class Quiet(WSGIRequestHandler):
        def log_message(self, *a):
            pass

    conn = psycopg.connect(args.dsn, autocommit=True)
    on_change, on_lifecycle = mark_pending(conn)
    app = NotificationApp(state, on_change, on_lifecycle)
    with make_server(args.host, args.port, app, handler_class=Quiet) as httpd:
        print(f"notifications on http://{args.host}:{args.port}/", file=sys.stderr)
        httpd.serve_forever()
    return 0


def cmd_backfill(args) -> int:
    from pm_advisor.ops.backfill import run_backfill
    log = JsonLog(component="backfill")
    _, source = graph_source(args)
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        engine = _engine(conn, source, blob_store(args), args, log)
        report = run_backfill(engine, args.name, batch_size=args.batch_size, max_batches=args.max_batches,
                              max_review_rate=args.max_review_rate, per_minute=args.per_minute)
    print("\n".join(report.lines()), file=sys.stderr)
    return 0 if not report.stopped_reason else 3


def cmd_simulate(args) -> int:
    from pm_advisor.ingest.catalog import Catalog
    from pm_advisor.ingest.store import register_projects
    from pm_advisor.ops.backfill import run_backfill
    from pm_advisor.ops.dashboard import render_text, snapshot
    from pm_advisor.sync.simulated import SimulatedDrive, load_folder

    clock = [dt.datetime(2027, 1, 4, 16, 0, tzinfo=dt.timezone.utc)]

    def advance(seconds):
        clock[0] += dt.timedelta(seconds=seconds)

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        if conn.execute("SELECT count(*) FROM pm.documents").fetchone()[0]:
            sys.exit("simulate writes sample data: point it at an empty test database")
        register_projects(conn, Catalog.from_projects_csv(args.sample_dir / "manifest-csv" / "projects.csv"))
        drive = SimulatedDrive(clock=lambda: clock[0])
        load_folder(drive, args.sample_dir)
        advance(3600)       # the library existed before the pipeline did
        blob_dir = Path(args.blob_dir or tempfile.mkdtemp(prefix="pm-advisor-blobs-"))
        args.blob_dir, args.blob_account = blob_dir, None
        engine = _engine(conn, drive, blob_store(args), args, JsonLog(component="sync", enabled=args.verbose))
        drive.subscribers.append(lambda _drive: engine.notify(clock[0]))

        bf = run_backfill(engine, "simulated", batch_size=args.batch_size, now_fn=lambda: clock[0])
        print("Backfill of the simulated library")
        print("  " + "\n  ".join(bf.lines()))

        def watch(label, action, until):
            """Do something in the library, then run the sync every 30 seconds
            until `until()` holds; report how long that took."""
            start = clock[0]
            action()
            for _ in range(60):
                advance(30)
                engine.tick(clock[0])
                if until():
                    print(f"{label}: shown correctly after {int((clock[0] - start).total_seconds() // 60)} min "
                          f"{int((clock[0] - start).total_seconds() % 60)} s")
                    return
            print(f"{label}: NOT shown within 30 minutes")

        def doc(path):
            return conn.execute("SELECT status FROM pm.documents WHERE source_uri = %s AND status <> 'superseded' "
                                "ORDER BY version DESC LIMIT 1", (path,)).fetchone()

        src = "PRJ-2401_Harborview-Medical-Office/02_contracts/SC-2401-03_BrightWire-Electrical.pdf"
        data = drive.download(drive._find(src).item_id)
        drive.delete(src)
        engine.tick(clock[0])
        print("\nChanges in the library (sync runs every 30 s; new files wait 10 min to settle)")
        watch("added " + src.rsplit("/", 1)[1], lambda: drive.upload(src, data),
              lambda: (doc(src) or ("",))[0] == "published")
        renamed = src.rsplit("/", 1)[0] + "/SC-2401-03 BrightWire signed.pdf"
        watch("renamed it", lambda: drive.rename(src, renamed.rsplit("/", 1)[1]),
              lambda: (doc(renamed) or ("",))[0] == "published")
        moved = "PRJ-2402_Willow-Creek-Elementary/02_contracts/SC-2401-03 BrightWire signed.pdf"
        watch("moved it to the PRJ-2402 folder", lambda: drive.move(renamed, "PRJ-2402_Willow-Creek-Elementary/02_contracts"),
              lambda: (doc(moved) or ("",))[0] == "in_review")
        gone = "PRJ-2403_Northgate-Logistics-Warehouse/02_contracts/SC-2403-05_Northwind-Dock.pdf"
        watch("deleted SC-2403-05_Northwind-Dock.pdf", lambda: drive.delete(gone),
              lambda: conn.execute("SELECT count(*) FROM pm.documents WHERE source_uri = %s AND status = 'deleted'",
                                   (gone,)).fetchone()[0] == 1)
        print("\n" + render_text(snapshot(conn, clock[0])))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="SharePoint sync")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, graph=True, blobs=True):
        sp.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_PIPELINE_DSN"), required=False)
        sp.add_argument("--settle-minutes", type=float, default=DEFAULT_SETTLE.total_seconds() / 60)
        sp.add_argument("--fixtures", type=Path, help="answer extraction from recorded responses (tests, demos)")
        if graph:
            sp.add_argument("--site-id", default=os.environ.get("PM_ADVISOR_GRAPH_SITE_ID"))
            sp.add_argument("--library", default=os.environ.get("PM_ADVISOR_GRAPH_LIBRARY", "Documents"))
            sp.add_argument("--drive-id", default=os.environ.get("PM_ADVISOR_GRAPH_DRIVE_ID"))
            sp.add_argument("--graph-url", default="https://graph.microsoft.com/v1.0")
        if blobs:
            sp.add_argument("--blob-dir", type=Path, default=os.environ.get("PM_ADVISOR_BLOB_DIR"))
            sp.add_argument("--blob-account", default=os.environ.get("PM_ADVISOR_BLOB_ACCOUNT_URL"))
            sp.add_argument("--blob-container", default="raw-documents")

    s = sub.add_parser("run", help="process notifications and land settled files")
    common(s)
    s.add_argument("--once", action="store_true")
    s.add_argument("--interval", type=float, default=30, help="seconds between ticks")
    s.add_argument("--poll-minutes", type=float, default=15, help="run the delta query at least this often")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("sweep", help="nightly full listing compared with the database")
    common(s)
    s.set_defaults(fn=cmd_sweep)
    s = sub.add_parser("subscribe", help="create or renew the change subscription")
    common(s, blobs=False)
    s.add_argument("--notification-url", required=True)
    s.set_defaults(fn=cmd_subscribe)
    s = sub.add_parser("webhook", help="receive Graph change notifications")
    s.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_PIPELINE_DSN"))
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8080)
    s.set_defaults(fn=cmd_webhook)
    s = sub.add_parser("backfill", help="first load, in batches")
    common(s)
    s.add_argument("--name", required=True)
    s.add_argument("--batch-size", type=int, default=100)
    s.add_argument("--max-batches", type=int)
    s.add_argument("--max-review-rate", type=float, default=0.3)
    s.add_argument("--per-minute", type=float, help="at most this many files a minute")
    s.set_defaults(fn=cmd_backfill)
    s = sub.add_parser("simulate", help="demo on a simulated library with the sample PDFs")
    common(s, graph=False)
    s.add_argument("--sample-dir", type=Path, default=SAMPLE_DIR)
    s.add_argument("--batch-size", type=int, default=10)
    s.add_argument("--verbose", action="store_true", help="print the JSON log lines too")
    s.set_defaults(fn=cmd_simulate, fixtures=FIXTURES)
    args = p.parse_args(argv)
    if not args.dsn:
        p.error("give --dsn or set PM_ADVISOR_PIPELINE_DSN")
    if args.cmd in ("run", "sweep", "subscribe", "backfill") and not (args.site_id or args.drive_id):
        p.error("give --site-id (and --library) or --drive-id")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
