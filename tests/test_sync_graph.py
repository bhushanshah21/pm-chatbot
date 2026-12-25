"""Step 8 without a database: the simulated library, the Graph client against
a fake Graph server, the notification endpoint and the blob store."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json

import pytest

from pm_advisor.sync.blobs import BlobError, LocalBlobStore
from pm_advisor.sync.graph import ClientSecretToken, GraphAuthError, GraphClient, GraphDrive, GraphError, StaticToken
from pm_advisor.sync.items import DeltaExpired, DriveItem
from pm_advisor.sync.simulated import ROOT_ID, FakeGraphServer, SimulatedDrive
from pm_advisor.sync.webhook import NotificationApp

T0 = dt.datetime(2027, 1, 4, 16, 0, tzinfo=dt.timezone.utc)
PDF = b"%PDF-1.4 fake"


def drive_with_files():
    d = SimulatedDrive(clock=lambda: T0)
    d.upload("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf", PDF + b"1")
    d.upload("PRJ-2401_Harborview/03_change-orders/CO-2401-001.pdf", PDF + b"2")
    d.upload("PRJ-2402_Willow/notes.docx", b"not a pdf")
    return d


def all_items(pages):
    return [i for p in pages for i in p.items]


# -- the simulated library behaves like Graph's delta query ---------------------

def test_first_delta_lists_everything_parents_first_without_paths():
    d = drive_with_files()
    pages = list(d.delta(None))
    items = all_items(pages)
    assert pages[-1].delta_link and items[0].is_root
    names = [i.name for i in items]
    assert names.index("PRJ-2401_Harborview") < names.index("02_contracts") < names.index("SC-2401-01.pdf")
    raw = d.to_graph(d._find("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf"))
    assert "path" not in raw["parentReference"]


def test_folder_rename_returns_only_the_folder():
    d = drive_with_files()
    link = list(d.delta(None))[-1].delta_link
    d.rename("PRJ-2401_Harborview", "PRJ-2401 Harborview Medical")
    changed = all_items(d.delta(link))
    assert [i.name for i in changed] == ["PRJ-2401 Harborview Medical"]


def test_delete_shows_a_deleted_facet_and_content_change_a_new_ctag():
    d = drive_with_files()
    link = list(d.delta(None))[-1].delta_link
    before = d.to_graph(d._find("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf"))["cTag"]
    d.upload("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf", PDF + b"v2")
    d.delete("PRJ-2401_Harborview/03_change-orders/CO-2401-001.pdf")
    changed = {i.name: i for i in all_items(d.delta(link))}
    assert changed["CO-2401-001.pdf"].deleted
    assert changed["SC-2401-01.pdf"].ctag != before and not changed["SC-2401-01.pdf"].deleted


def test_expired_token():
    d = drive_with_files()
    link = list(d.delta(None))[-1].delta_link
    d.expire_tokens()
    d.upload("x.pdf", PDF)
    with pytest.raises(DeltaExpired):
        list(d.delta(link))


def test_drive_item_from_graph():
    item = DriveItem.from_graph({
        "id": "A1", "name": "SC-2401-01.PDF", "parentReference": {"id": "F1", "driveId": "D"},
        "file": {"mimeType": "application/pdf", "hashes": {"quickXorHash": "abc="}},
        "size": 10, "cTag": "c1", "eTag": "e1", "lastModifiedDateTime": "2027-01-04T16:00:00Z"})
    assert item.is_pdf and item.parent_id == "F1" and item.quick_xor_hash == "abc=" and item.modified_at == T0
    assert DriveItem.from_graph({"id": "R", "name": "root", "root": {}, "folder": {}}).is_root
    assert DriveItem.from_graph({"id": "X", "deleted": {"state": "deleted"}}).deleted


# -- the Graph client against a fake Graph server -------------------------------

@pytest.fixture
def graph():
    d = drive_with_files()
    for n in range(30):
        d.upload(f"PRJ-2403_Northgate/02_contracts/SC-2403-{n:02d}.pdf", PDF + bytes([n]))
    with FakeGraphServer(d, page_size=10) as server:
        sleeps = []
        client = GraphClient(StaticToken(server.token), base_url=server.graph_url, sleep=sleeps.append)
        yield d, server, client, sleeps


def test_delta_follows_next_links_and_returns_a_delta_link(graph):
    d, server, client, _ = graph
    drive_id = client.drive_id(server.site_id, "Documents")
    pages = list(client.delta(drive_id, None))
    assert len(pages) > 3 and all(p.next_link for p in pages[:-1]) and pages[-1].delta_link
    assert len(all_items(pages)) == len([i for i in d.items.values() if not i.deleted])
    d.rename("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf", "SC-2401-01 signed.pdf")
    again = all_items(client.delta(drive_id, pages[-1].delta_link))
    assert [i.name for i in again] == ["SC-2401-01 signed.pdf"]


def test_unknown_library_name(graph):
    _, server, client, _ = graph
    with pytest.raises(GraphError, match="no document library named"):
        client.drive_id(server.site_id, "Wrong")


def test_throttling_honors_retry_after(graph):
    d, server, client, sleeps = graph
    server.faults = [429, 429, 503]
    pages = list(client.delta(d.drive_id, None))
    assert pages[-1].delta_link
    assert sleeps == [1.0, 1.0, 1.0] and client.throttled == 2


def test_gives_up_after_five_retries(graph):
    d, server, client, sleeps = graph
    server.faults = [429] * 6
    with pytest.raises(GraphError) as exc:
        list(client.delta(d.drive_id, None))
    assert exc.value.kind == "throttled" and len(sleeps) == 5


def test_auth_errors_are_not_retried(graph):
    d, server, _, sleeps = graph
    bad = GraphClient(StaticToken("wrong"), base_url=server.graph_url, sleep=sleeps.append)
    with pytest.raises(GraphAuthError) as exc:
        list(bad.delta(d.drive_id, None))
    assert exc.value.kind == "auth" and sleeps == []
    server.faults = [403]
    good = GraphClient(StaticToken(server.token), base_url=server.graph_url, sleep=sleeps.append)
    with pytest.raises(GraphAuthError):
        good.download(d.drive_id, d._find("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf").item_id)


def test_expired_delta_link_raises(graph):
    d, _, client, _ = graph
    link = list(client.delta(d.drive_id, None))[-1].delta_link
    d.expire_tokens()
    d.upload("y.pdf", PDF)
    with pytest.raises(DeltaExpired):
        list(client.delta(d.drive_id, link))


def test_download_follows_the_redirect_without_the_graph_token(graph):
    d, server, client, _ = graph
    item_id = d._find("PRJ-2401_Harborview/02_contracts/SC-2401-01.pdf").item_id
    assert GraphDrive(client, d.drive_id).download(item_id) == PDF + b"1"
    methods = [p for _, p in server.requests]
    assert any(p.endswith(f"/items/{item_id}/content") for p in methods)
    assert any(p == f"/download/{item_id}" for p in methods)


def test_subscription_create_and_renew(graph):
    d, server, client, _ = graph
    sub = client.create_subscription(d.drive_id, "https://example.test/graph", "s" * 32, T0 + dt.timedelta(days=2))
    assert server.subscriptions[sub["id"]]["resource"] == f"/drives/{d.drive_id}/root"
    client.renew_subscription(sub["id"], T0 + dt.timedelta(days=3))
    assert server.subscriptions[sub["id"]]["expirationDateTime"].startswith("2027-01-07")


def test_client_secret_token_is_cached(graph):
    _, server, _, _ = graph
    tokens = ClientSecretToken("tenant", "client", "secret", authority=server.base)
    assert tokens() == server.token and tokens() == server.token
    assert sum(1 for _, p in server.requests if p.endswith("/oauth2/v2.0/token")) == 1


# -- the notification endpoint ---------------------------------------------------

STATE = "client-state-secret-0123456789"


def call(app, method="POST", query="", body=None, path="/"):
    raw = json.dumps(body).encode() if body is not None else b""
    env = {"REQUEST_METHOD": method, "QUERY_STRING": query, "PATH_INFO": path,
           "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw)}
    out = {}

    def start(status, headers):
        out["status"], out["headers"] = status, dict(headers)
    body_out = b"".join(app(env, start))
    return out["status"], out["headers"], body_out


def test_validation_token_is_echoed_as_plain_text():
    app = NotificationApp(STATE, on_change=lambda s: None)
    status, headers, body = call(app, query="validationToken=Validation%3A+abc+123")
    assert status.startswith("200") and headers["Content-Type"] == "text/plain" and body == b"Validation: abc 123"


def test_only_notifications_with_our_client_state_count():
    seen, life = [], []
    app = NotificationApp(STATE, on_change=seen.append, on_lifecycle=lambda s, e: life.append((s, e)))
    status, _, _ = call(app, body={"value": [
        {"subscriptionId": "sub-1", "clientState": STATE, "changeType": "updated"},
        {"subscriptionId": "sub-2", "clientState": "guess", "changeType": "updated"},
        {"subscriptionId": "sub-3", "changeType": "updated"},
        {"subscriptionId": "sub-1", "clientState": STATE, "lifecycleEvent": "reauthorizationRequired"}]})
    assert status.startswith("202") and seen == ["sub-1"] and life == [("sub-1", "reauthorizationRequired")]
    assert app.rejected == 2


def test_bad_requests():
    app = NotificationApp(STATE, on_change=lambda s: None)
    assert call(app, method="GET")[0].startswith("405")
    assert call(app, body=["not", "an", "object"])[0].startswith("400")
    with pytest.raises(ValueError):
        NotificationApp("short", on_change=lambda s: None)


# -- blobs -------------------------------------------------------------------------

def test_local_blob_store_keeps_one_copy_per_hash(tmp_path):
    store = LocalBlobStore(tmp_path)
    sha = hashlib.sha256(PDF).hexdigest()
    uri = store.put(sha, PDF)
    assert uri == store.put(sha, PDF) and uri.startswith("file://")
    with store.local_file(sha) as path:
        assert path.read_bytes() == PDF
    with pytest.raises(BlobError):
        store.put(sha, PDF + b"tampered")
    with pytest.raises(BlobError):
        with store.local_file("0" * 64):
            pass


def test_root_item_constant():
    assert SimulatedDrive().items[ROOT_ID].is_folder


def test_review_screen_finds_landed_copies_by_hash(tmp_path):
    from pm_advisor.sync.blobs import BlobPdfStore
    sha = hashlib.sha256(PDF).hexdigest()
    LocalBlobStore(tmp_path).put(sha, PDF)
    store = BlobPdfStore(tmp_path)
    assert store.path_for("any/name/now.pdf", sha).read_bytes() == PDF
    assert store.path_for("x.pdf", "1" * 64) is None
