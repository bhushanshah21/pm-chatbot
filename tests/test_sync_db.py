"""Step 8 done line on a simulated library: a file added, renamed, moved or
deleted shows up correctly within minutes, end to end into what the chatbot
can read. Plus the nightly sweep, versions, duplicates, broken files, the
Graph client path over HTTP, the backfill runner, the dashboard and alerts.

The sync runs on a fake clock: each test says when things happen, and the
"within minutes" checks measure that clock.
"""

from __future__ import annotations

import datetime as dt
import shutil
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest

from pm_advisor.db.session import project_scope
from pm_advisor.extract.client import FixtureExtractor
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.store import register_projects
from pm_advisor.ops.alerts import check
from pm_advisor.ops.backfill import run_backfill
from pm_advisor.ops.dashboard import render_text, snapshot
from pm_advisor.ops.web import OpsApp
from pm_advisor.sync.blobs import LocalBlobStore
from pm_advisor.sync.engine import SyncEngine
from pm_advisor.sync.graph import GraphAuthError, GraphClient, GraphDrive, StaticToken
from pm_advisor.sync.process import IngestProcessor
from pm_advisor.sync.simulated import FakeGraphServer, SimulatedDrive, load_folder
from pm_advisor.sync.webhook import keep_subscription, mark_pending

from .ingest_helpers import PROJECTS_CSV, SAMPLE_DIR

FIXTURES = Path(__file__).resolve().parents[1] / "testdata" / "extraction-fixtures"
T0 = dt.datetime(2027, 1, 4, 16, 0, tzinfo=dt.timezone.utc)     # a Monday
TICK = dt.timedelta(seconds=30)
H = "PRJ-2401_Harborview-Medical-Office"
TERRAFIRM = f"{H}/02_contracts/SC-2401-01_TerraFirm-Excavation.pdf"
GRANITE = f"{H}/02_contracts/SC-2401-02_Granite-Line.pdf"
CO_001 = f"{H}/03_change-orders/CO-2401-001_Approved.pdf"
W = "PRJ-2402_Willow-Creek-Elementary"


@dataclass
class Lib:
    conn: psycopg.Connection
    chatbot: psycopg.Connection
    drive: SimulatedDrive
    engine: SyncEngine
    blobs: LocalBlobStore
    clock: list

    @property
    def now(self) -> dt.datetime:
        return self.clock[0]

    def advance(self, delta: dt.timedelta) -> None:
        self.clock[0] += delta

    def run_until(self, done, limit: dt.timedelta = dt.timedelta(minutes=30)) -> dt.timedelta:
        """Tick every 30 seconds until done() holds; return how long it took."""
        start = self.now
        while self.now - start < limit:
            self.advance(TICK)
            self.engine.tick(self.now)
            if done():
                return self.now - start
        raise AssertionError(f"not done within {limit}")

    def status(self, path: str) -> str | None:
        row = self.conn.execute(
            """SELECT status FROM pm.documents WHERE source_uri = %s AND status <> 'superseded'
               ORDER BY version DESC LIMIT 1""", (path,)).fetchone()
        return row[0] if row else None

    def contracts(self, project: str) -> list[str]:
        with project_scope(self.chatbot, [project]):
            return sorted(r[0] for r in self.chatbot.execute("SELECT contract_id FROM api.contracts"))

    def chatbot_sees(self, project: str, sql: str) -> int:
        with project_scope(self.chatbot, [project]):
            return self.chatbot.execute(sql).fetchone()[0]


def make_lib(dsns, tmp_path, folders=(H,), extractor=True, settle=dt.timedelta(minutes=10)) -> Lib:
    conn = psycopg.connect(dsns["pm_pipeline"], autocommit=True)
    chatbot = psycopg.connect(dsns["pm_chatbot"], autocommit=True)
    register_projects(conn, Catalog.from_projects_csv(PROJECTS_CSV))
    clock = [T0]
    drive = SimulatedDrive(clock=lambda: clock[0])
    src = tmp_path / "library"
    for f in folders:
        shutil.copytree(SAMPLE_DIR / f, src / f)
    load_folder(drive, src)
    clock[0] += dt.timedelta(hours=1)
    blobs = LocalBlobStore(tmp_path / "blobs")
    engine = SyncEngine(conn, drive, blobs,
                        IngestProcessor(blobs, FixtureExtractor(FIXTURES) if extractor else None), settle=settle)
    drive.subscribers.append(lambda _d: engine.notify(clock[0]))
    engine.tick(clock[0])                # first delta: lists the library; files are old, so they land
    return Lib(conn, chatbot, drive, engine, blobs, clock)


@pytest.fixture
def new_lib(empty_database, tmp_path):
    """make_lib for this test's database. Connections are closed at the end,
    so the database can be dropped by an admin that isn't a superuser."""
    made = []

    def make(**kw):
        made.append(make_lib(empty_database, tmp_path, **kw))
        return made[-1]
    yield make
    for lib in made:
        lib.conn.close()
        lib.chatbot.close()


@pytest.fixture
def lib(new_lib):
    return new_lib()


# -- the done line -------------------------------------------------------------------

def test_first_sync_lands_and_publishes_the_library(lib):
    statuses = dict(lib.conn.execute("SELECT status, count(*) FROM pm.documents GROUP BY 1").fetchall())
    assert statuses == {"published": 8}
    assert lib.contracts("PRJ-2401") == ["SC-2401-01", "SC-2401-02", "SC-2401-03", "SC-2401-04"]
    # Every document points back at its SharePoint item and its raw copy.
    rows = lib.conn.execute("SELECT sharepoint_item_id, sharepoint_drive_id, blob_uri FROM pm.documents").fetchall()
    assert all(r[0] and r[1] == lib.drive.drive_id and r[2].startswith("file://") for r in rows)


def test_added_file_shows_up_within_minutes(lib):
    data = (SAMPLE_DIR / W / "02_contracts" / "SC-2402-01_Pinnacle-Roofing.pdf").read_bytes()
    path = f"{W}/02_contracts/SC-2402-01_Pinnacle-Roofing.pdf"
    lib.drive.upload(path, data)
    took = lib.run_until(lambda: lib.status(path) == "published")
    # The design's 10-minute settle time, plus at most one sync interval.
    assert dt.timedelta(minutes=10) <= took <= dt.timedelta(minutes=11)
    assert lib.contracts("PRJ-2402") == ["SC-2402-01"]


def test_a_file_still_changing_waits(lib):
    data = (SAMPLE_DIR / W / "02_contracts" / "SC-2402-01_Pinnacle-Roofing.pdf").read_bytes()
    path = f"{W}/02_contracts/SC-2402-01_Pinnacle-Roofing.pdf"
    lib.drive.upload(path, data[:2000])            # first part of an upload
    for _ in range(12):                            # six minutes of ticks
        lib.advance(TICK)
        lib.engine.tick(lib.now)
    lib.drive.upload(path, data)                   # the rest arrives; the clock starts again
    took = lib.run_until(lambda: lib.status(path) == "published")
    assert took >= dt.timedelta(minutes=10)
    assert lib.drive.downloads == 8 + 1            # the partial file was never fetched


def test_renamed_file_keeps_its_document_and_figures(lib):
    doc_before = lib.conn.execute("SELECT document_id FROM pm.documents WHERE source_uri = %s",
                                  (TERRAFIRM,)).fetchone()[0]
    new = f"{H}/02_contracts/SC-2401-01 TerraFirm (signed).pdf"
    lib.drive.rename(TERRAFIRM, new.rsplit("/", 1)[1])
    took = lib.run_until(lambda: lib.status(new) == "published")
    assert took <= dt.timedelta(minutes=1)
    assert lib.conn.execute("SELECT document_id FROM pm.documents WHERE source_uri = %s", (new,)).fetchone()[0] \
        == doc_before
    assert "SC-2401-01" in lib.contracts("PRJ-2401")
    assert lib.drive.downloads == 8                # a rename downloads nothing


def test_file_moved_to_another_project_goes_to_review_and_leaves_the_chatbot(lib):
    lib.drive.move(TERRAFIRM, f"{W}/02_contracts")
    new = f"{W}/02_contracts/SC-2401-01_TerraFirm-Excavation.pdf"
    took = lib.run_until(lambda: lib.status(new) == "in_review")
    assert took <= dt.timedelta(minutes=1)
    assert "SC-2401-01" not in lib.contracts("PRJ-2401") and lib.contracts("PRJ-2402") == []
    reasons = lib.conn.execute("SELECT reasons FROM pm.review_queue WHERE source_uri = %s", (new,)).fetchone()[0]
    assert "from the PRJ-2401 folder to the PRJ-2402 folder" in reasons[0]
    # The contract's change orders and SOV lines leave with it from every view.
    assert lib.chatbot_sees("PRJ-2401", "SELECT count(*) FROM api.sov_lines WHERE contract_id = 'SC-2401-01'") == 0
    assert lib.chatbot_sees("PRJ-2401", "SELECT count(*) FROM api.contract_summary WHERE contract_id = 'SC-2401-01'") == 0


def test_deleted_file_leaves_the_chatbot_at_once(lib):
    assert lib.chatbot_sees("PRJ-2401", "SELECT count(*) FROM api.chunks") == 0   # not indexed in this test
    approved = lib.chatbot_sees(
        "PRJ-2401", "SELECT approved_change_total FROM api.contract_summary WHERE contract_id = 'SC-2401-01'")
    assert approved > 0
    lib.drive.delete(CO_001)
    took = lib.run_until(lambda: lib.status(CO_001) == "deleted")
    assert took <= dt.timedelta(minutes=1)
    assert lib.chatbot_sees("PRJ-2401", "SELECT count(*) FROM api.change_orders WHERE co_id = 'CO-2401-001'") == 0
    assert lib.chatbot_sees("PRJ-2401", "SELECT count(*) FROM api.co_line_items WHERE co_id = 'CO-2401-001'") == 0
    after = lib.chatbot_sees(
        "PRJ-2401", "SELECT approved_change_total FROM api.contract_summary WHERE contract_id = 'SC-2401-01'")
    assert after < approved
    # The raw copy and its history stay for audit.
    sha = lib.conn.execute("SELECT sha256 FROM pm.documents WHERE source_uri = %s", (CO_001,)).fetchone()[0]
    with lib.blobs.local_file(sha) as p:
        assert p.exists()
    assert lib.conn.execute("SELECT count(*) FROM pm.ingest_runs r JOIN pm.documents d USING (document_id) "
                            "WHERE d.source_uri = %s", (CO_001,)).fetchone()[0] > 0


def test_search_index_follows_the_library(new_lib):
    from pm_advisor.search.embed import FakeEmbedder
    lib = new_lib(folders=())
    lib.engine.processor.embedder = FakeEmbedder()
    lib.drive.upload(GRANITE, (SAMPLE_DIR / GRANITE).read_bytes())
    lib.run_until(lambda: lib.status(GRANITE) == "published")
    chunks = "SELECT count(*) FROM api.chunks WHERE contract_id = 'SC-2401-02'"
    assert lib.chatbot_sees("PRJ-2401", chunks) > 0
    lib.drive.delete(GRANITE)
    lib.run_until(lambda: lib.status(GRANITE) == "deleted")
    assert lib.chatbot_sees("PRJ-2401", chunks) == 0


def test_restored_file_comes_back(lib):
    item_id = lib.drive.delete(GRANITE)
    lib.run_until(lambda: lib.status(GRANITE) == "deleted")
    lib.drive.restore(item_id)
    lib.run_until(lambda: lib.status(GRANITE) == "published")
    assert "SC-2401-02" in lib.contracts("PRJ-2401")
    assert lib.conn.execute("SELECT count(*) FROM pm.documents WHERE source_uri = %s", (GRANITE,)).fetchone()[0] == 1


def test_folder_rename_moves_every_file_in_it(lib):
    lib.drive.rename(f"{H}/02_contracts", "02 Subcontracts")
    lib.run_until(lambda: lib.status(f"{H}/02 Subcontracts/SC-2401-02_Granite-Line.pdf") == "published")
    paths = [r[0] for r in lib.conn.execute("SELECT source_uri FROM pm.documents WHERE doc_type = 'subcontract'")]
    assert len(paths) == 4 and all(p.startswith(f"{H}/02 Subcontracts/") for p in paths)
    assert len(lib.contracts("PRJ-2401")) == 4


def test_new_version_supersedes_the_old_one_when_it_publishes(lib):
    old_id = lib.conn.execute("SELECT document_id FROM pm.documents WHERE source_uri = %s", (GRANITE,)).fetchone()[0]
    lib.drive.upload(GRANITE, lib.drive.download(lib.drive._find(GRANITE).item_id) + b"\n% revised\n")
    lib.run_until(lambda: lib.conn.execute("SELECT count(*) FROM pm.documents WHERE source_uri = %s",
                                           (GRANITE,)).fetchone()[0] == 2)
    new_id, version, supersedes, status = lib.conn.execute(
        "SELECT document_id, version, supersedes_id, status FROM pm.documents WHERE source_uri = %s AND version = 2",
        (GRANITE,)).fetchone()
    assert version == 2 and supersedes == old_id
    # No recorded answer for the new bytes, so extraction sends it to review;
    # it matched as a new version, not as a duplicate contract number.
    assert status == "in_review"
    assert not any("already" in r for r in lib.conn.execute(
        "SELECT output->'document_reasons' FROM pm.ingest_runs WHERE document_id = %s AND stage = 'match'",
        (new_id,)).fetchone()[0])
    # The old version stays published until the new one is.
    assert "SC-2401-02" in lib.contracts("PRJ-2401")
    lib.conn.execute("UPDATE pm.documents SET status = 'published' WHERE document_id = %s", (new_id,))
    assert lib.conn.execute("SELECT status FROM pm.documents WHERE document_id = %s", (old_id,)).fetchone()[0] \
        == "superseded"


def test_deleting_a_file_hides_every_version(lib):
    lib.drive.upload(GRANITE, lib.drive.download(lib.drive._find(GRANITE).item_id) + b"\n% revised\n")
    lib.run_until(lambda: lib.conn.execute("SELECT count(*) FROM pm.documents WHERE source_uri = %s",
                                           (GRANITE,)).fetchone()[0] == 2)
    lib.drive.delete(GRANITE)
    lib.run_until(lambda: "SC-2401-02" not in lib.contracts("PRJ-2401"))
    assert {r[0] for r in lib.conn.execute("SELECT status FROM pm.documents WHERE source_uri = %s", (GRANITE,))} \
        == {"deleted"}


# -- safety nets -------------------------------------------------------------------------

def test_missed_notification_is_caught_by_the_nightly_sweep(lib):
    lib.drive.drop_notifications = True
    data = (SAMPLE_DIR / W / "02_contracts" / "SC-2402-01_Pinnacle-Roofing.pdf").read_bytes()
    path = f"{W}/02_contracts/SC-2402-01_Pinnacle-Roofing.pdf"
    lib.drive.upload(path, data)
    lib.drive.delete(GRANITE)
    for _ in range(40):                     # 20 minutes with no notification: nothing happens
        lib.advance(TICK)
        lib.engine.tick(lib.now)
    assert lib.status(path) is None and lib.status(GRANITE) == "published"
    lib.advance(dt.timedelta(hours=8))
    report = lib.engine.sweep(lib.now)
    lib.engine.land_settled(lib.now)
    assert report.full_listing
    assert lib.status(path) == "published" and lib.status(GRANITE) == "deleted"


def test_poll_interval_is_a_fallback_without_notifications(lib):
    lib.drive.drop_notifications = True
    lib.drive.rename(GRANITE, "SC-2401-02 Granite.pdf")
    lib.advance(dt.timedelta(minutes=16))
    lib.engine.tick(lib.now, poll_every=dt.timedelta(minutes=15))
    assert lib.status(f"{H}/02_contracts/SC-2401-02 Granite.pdf") == "published"


def test_expired_delta_link_falls_back_to_a_full_listing(lib):
    lib.drive.drop_notifications = True
    lib.drive.delete(GRANITE)
    lib.drive.expire_tokens()
    lib.engine.notify(lib.now)
    report = lib.engine.tick(lib.now)
    assert report.full_listing and lib.status(GRANITE) == "deleted"


def test_same_bytes_elsewhere_is_a_duplicate(lib):
    data = lib.drive.download(lib.drive._find(GRANITE).item_id)
    copy = f"{H}/02_contracts/Copy of SC-2401-02.pdf"
    lib.drive.upload(copy, data)
    lib.run_until(lambda: lib.conn.execute("SELECT state FROM ops.source_items WHERE path = %s",
                                           (copy,)).fetchone()[0] == "duplicate")
    assert lib.conn.execute("SELECT count(*) FROM pm.documents").fetchone()[0] == 8


def test_non_pdf_files_are_ignored_and_renaming_away_from_pdf_withdraws(lib):
    lib.drive.upload(f"{H}/notes.txt", b"meeting notes")
    lib.drive.rename(GRANITE, "SC-2401-02_Granite-Line.pdf.old")
    lib.run_until(lambda: lib.status(GRANITE) == "deleted")
    assert lib.conn.execute("SELECT count(*) FROM ops.source_items WHERE state = 'ignored'").fetchone()[0] == 2
    assert "SC-2401-02" not in lib.contracts("PRJ-2401")


def test_broken_pdf_is_quarantined_and_retried_on_its_next_change(lib):
    path = f"{W}/02_contracts/SC-2402-01_Pinnacle-Roofing.pdf"
    lib.drive.upload(path, b"%PDF-1.7 this upload was cut off")
    lib.run_until(lambda: lib.status(path) == "quarantined")
    item = lib.conn.execute("SELECT state FROM ops.source_items WHERE path = %s", (path,)).fetchone()[0]
    assert item == "quarantined"
    # updated_at is the database's own clock, not the test's.
    real_now = dt.datetime.now(dt.timezone.utc)
    assert any(a.name == "failed_documents" for a in check(lib.conn, real_now, expect_subscription=False))
    lib.drive.upload(path, (SAMPLE_DIR / W / "02_contracts" / "SC-2402-01_Pinnacle-Roofing.pdf").read_bytes())
    lib.run_until(lambda: lib.status(path) == "published")


def test_change_order_landing_before_its_contract_waits_then_matches(new_lib):
    lib = new_lib(folders=())
    co = f"{W}/03_change-orders/CO-2402-001_Approved.pdf"
    sc = f"{W}/02_contracts/SC-2402-01_Pinnacle-Roofing.pdf"
    lib.drive.upload(co, (SAMPLE_DIR / co).read_bytes())
    lib.run_until(lambda: lib.status(co) == "pending_link")
    lib.drive.upload(sc, (SAMPLE_DIR / sc).read_bytes())
    lib.run_until(lambda: lib.status(co) == "published")
    assert lib.status(sc) == "published"


# -- Graph over HTTP, notifications and subscriptions -----------------------------------------

def test_sync_through_the_graph_client(empty_database, tmp_path):
    conn = psycopg.connect(empty_database["pm_pipeline"], autocommit=True)
    register_projects(conn, Catalog.from_projects_csv(PROJECTS_CSV))
    clock = [T0]
    drive = SimulatedDrive(clock=lambda: clock[0])
    shutil.copytree(SAMPLE_DIR / H, tmp_path / "lib" / H)
    load_folder(drive, tmp_path / "lib")
    clock[0] += dt.timedelta(hours=1)
    with FakeGraphServer(drive, page_size=3) as server:
        sleeps = []
        client = GraphClient(StaticToken(server.token), base_url=server.graph_url, sleep=sleeps.append)
        blobs = LocalBlobStore(tmp_path / "blobs")
        source = GraphDrive(client, client.drive_id(server.site_id, "Documents"))
        engine = SyncEngine(conn, source, blobs, IngestProcessor(blobs, FixtureExtractor(FIXTURES)))
        server.faults = [429]
        engine.tick(clock[0])
        assert dict(conn.execute("SELECT status, count(*) FROM pm.documents GROUP BY 1").fetchall()) == {"published": 8}
        assert sleeps == [1.0]

        # Subscription: created, then kept, then renewed when it nears expiry.
        state = "client-state-secret-0123456789"
        assert keep_subscription(conn, client, source.drive_id, "https://x.test/graph", state, clock[0]) == "created"
        assert keep_subscription(conn, client, source.drive_id, "https://x.test/graph", state, clock[0]) == "kept"
        assert keep_subscription(conn, client, source.drive_id, "https://x.test/graph", state,
                                 clock[0] + dt.timedelta(hours=20)) == "renewed"
        sub_id = engine.state()["subscription_id"]

        # A notification marks the library pending; the next tick reads the change.
        drive.rename(GRANITE, "SC-2401-02 renamed.pdf")
        on_change, _ = mark_pending(conn, lambda: clock[0])
        on_change(sub_id)
        assert engine.state()["pending_since"] is not None
        clock[0] += TICK
        engine.tick(clock[0])
        assert conn.execute("SELECT count(*) FROM pm.documents WHERE source_uri LIKE %s",
                            ("%SC-2401-02 renamed.pdf",)).fetchone()[0] == 1
        assert engine.state()["pending_since"] is None

        # Access removed: recorded, alerted, and the sync stops cleanly.
        server.token = "rotated"
        drive.delete(TERRAFIRM)
        engine.notify(clock[0])
        report = engine.tick(clock[0])
        assert report.errors and engine.state()["last_error_kind"] == "auth"
        assert any(a.name == "graph_auth" for a in check(conn, clock[0]))
        with pytest.raises(GraphAuthError):
            keep_subscription(conn, client, source.drive_id, "https://x.test/graph", state,
                              clock[0] + dt.timedelta(days=5))
    conn.close()


# -- backfill ------------------------------------------------------------------------------

def test_backfill_runs_in_batches_and_resumes(new_lib, tmp_path):
    lib = new_lib(folders=(), extractor=False)
    for folder in ("PRJ-2401_Harborview-Medical-Office", W, "PRJ-2403_Northgate-Logistics-Warehouse"):
        shutil.copytree(SAMPLE_DIR / folder, tmp_path / "more" / folder)
    load_folder(lib.drive, tmp_path / "more")
    lib.advance(dt.timedelta(hours=1))
    first = run_backfill(lib.engine, "initial", batch_size=5, max_batches=2, now_fn=lambda: lib.now)
    assert first.listed == 25 and [b.files for b in first.batches] == [5, 5] and first.remaining == 15
    rest = run_backfill(lib.engine, "initial", batch_size=5, now_fn=lambda: lib.now)
    assert [b.batch_no for b in rest.batches] == [3, 4, 5] and rest.remaining == 0
    assert lib.conn.execute("SELECT count(*) FROM pm.documents").fetchone()[0] == 25
    rows = lib.conn.execute("SELECT batch_no, files, landed, review_rate FROM ops.backfill_batches "
                            "ORDER BY batch_no").fetchall()
    assert [r[0] for r in rows] == [1, 2, 3, 4, 5] and sum(r[2] for r in rows) == 25
    assert all(r[3] == 0 for r in rows)          # stages 2 to 4: all matched, none to review
    again = run_backfill(lib.engine, "initial", batch_size=5, now_fn=lambda: lib.now)
    assert again.batches == [] and again.remaining == 0


def test_backfill_stops_when_too_many_need_review(new_lib):
    lib = new_lib(folders=(), extractor=False)
    for n in range(4):   # contracts filed under a folder with no project number: all go to review
        lib.drive.upload(f"Unsorted/scan-{n}.pdf", (SAMPLE_DIR / GRANITE).read_bytes() + bytes([n]))
    lib.drive.upload("Unsorted/zz-later.pdf", (SAMPLE_DIR / TERRAFIRM).read_bytes())
    lib.advance(dt.timedelta(hours=1))
    report = run_backfill(lib.engine, "initial", batch_size=4, max_review_rate=0.3, now_fn=lambda: lib.now)
    assert len(report.batches) == 1 and report.batches[0].review_rate == 1.0
    assert "above 30%" in report.stopped_reason and report.remaining == 1


def test_backfill_respects_the_rate_limit(new_lib, tmp_path):
    lib = new_lib(folders=(), extractor=False)
    shutil.copytree(SAMPLE_DIR / W, tmp_path / "w" / W)
    load_folder(lib.drive, tmp_path / "w")
    lib.advance(dt.timedelta(hours=1))
    waits = []
    run_backfill(lib.engine, "slow", batch_size=10, per_minute=600, now_fn=lambda: lib.now, sleep=waits.append)
    assert len(waits) == 7 and all(0 <= w <= 0.1 for w in waits)


# -- dashboard and alerts ---------------------------------------------------------------------

def test_dashboard_and_alerts(lib):
    lib.drive.move(TERRAFIRM, f"{W}/02_contracts")
    lib.run_until(lambda: lib.conn.execute("SELECT count(*) FROM pm.review_queue").fetchone()[0] == 1)
    snap = snapshot(lib.conn, lib.now)
    assert snap.by_status == {"published": 7, "in_review": 1} and len(snap.review_backlog) == 1
    text = render_text(snap)
    assert "Review backlog: 1 documents, 0 older than 2 business days" in text

    names = {a.name for a in check(lib.conn, lib.now)}
    assert names == {"subscription"}     # first sweep happened at the first listing; no webhook yet

    # Monday 16:00 + 3 days = Thursday: 3 business days in review.
    later = lib.now + dt.timedelta(days=3)
    alerts = {a.name: a for a in check(lib.conn, later, dead_letters={"field-extract": 2, "land": 0},
                                       cert_expires=later + dt.timedelta(days=12),
                                       eval_scores={"field_accuracy_amounts_ids": 0.98,
                                                    "retrieval_recall_at_5": 0.93})}
    assert set(alerts) == {"review_backlog", "sweep_overdue", "subscription", "dead_letters",
                           "graph_cert_expiry", "eval_drop"}
    assert alerts["dead_letters"].count == 2 and alerts["dead_letters"].severity == "critical"
    assert alerts["eval_drop"].severity == "critical" and "98.0%" in alerts["eval_drop"].message


def test_review_backlog_counts_business_days(lib):
    friday_evening = dt.datetime(2027, 1, 8, 18, 0, tzinfo=dt.timezone.utc)
    lib.conn.execute("UPDATE pm.documents SET status = 'in_review', updated_at = %s WHERE source_uri = %s",
                     (friday_evening, GRANITE))
    tuesday = dt.datetime(2027, 1, 12, 9, 0, tzinfo=dt.timezone.utc)      # Mon + Tue = 2 business days
    wednesday = tuesday + dt.timedelta(days=1)
    assert not any(a.name == "review_backlog" for a in check(lib.conn, tuesday, expect_subscription=False))
    assert any(a.name == "review_backlog" for a in check(lib.conn, wednesday, expect_subscription=False))


def test_stuck_stage_and_settle_alerts(lib):
    lib.conn.execute("UPDATE pm.documents SET status = 'matched', updated_at = %s WHERE source_uri = %s",
                     (lib.now - dt.timedelta(hours=3), GRANITE))
    lib.conn.execute("UPDATE ops.source_items SET state = 'settling', modified_at = %s WHERE path = %s",
                     (lib.now - dt.timedelta(hours=2), TERRAFIRM))
    names = {a.name for a in check(lib.conn, lib.now, expect_subscription=False)}
    assert {"stage_stuck", "settle_stuck"} <= names


def test_ops_page_and_json(lib):
    import io
    import json

    app = OpsApp(lambda: psycopg.connect(lib.conn.info.dsn, password=lib.conn.info.password, autocommit=True),
                 now_fn=lambda: lib.now, expect_subscription=False)

    def get(path):
        out = {}
        body = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": path, "wsgi.input": io.BytesIO()},
                            lambda s, h: out.update(status=s)))
        return out["status"], body
    status, body = get("/")
    assert status.startswith("200") and b"PM advisor pipeline" in body and b"No alerts." in body
    status, body = get("/status.json")
    data = json.loads(body)
    assert data["by_status"] == {"published": 8} and data["alerts"] == []
    assert get("/nope")[0].startswith("404")


def test_the_chatbot_cannot_read_ops(lib):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with project_scope(lib.chatbot, ["PRJ-2401"]):
            lib.chatbot.execute("SELECT count(*) FROM ops.source_items")
