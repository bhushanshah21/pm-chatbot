"""The endpoint Graph sends change notifications to, and subscription upkeep.

Graph posts to notificationUrl:
  * once, when the subscription is created, with ?validationToken=...: the
    token must come back as text/plain within 10 seconds;
  * then {"value": [{"subscriptionId", "clientState", "resource",
    "changeType", ...}]} whenever something in the library changes. The
    body doesn't say what changed, so the endpoint only marks the library
    as pending (a quick database write) and answers 202; the sync loop runs
    the delta query.
Lifecycle notifications (reauthorizationRequired, subscriptionRemoved,
missed) go to the same app at /lifecycle: the library is marked pending, and
for a removed subscription the next renew creates a new one.

Every notification must carry the clientState we set; anything else is
dropped (and counted) without touching the database.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
from urllib.parse import parse_qs

from pm_advisor.sync.graph import GraphError

MAX_BODY = 1_000_000
DEFAULT_LIFETIME = dt.timedelta(days=2)
RENEW_WHEN_LEFT = dt.timedelta(hours=36)


class NotificationApp:
    """WSGI app. on_change(subscription_id) and on_lifecycle(subscription_id,
    event) are called for each valid notification."""

    def __init__(self, client_state: str, on_change, on_lifecycle=None):
        if not client_state or len(client_state) < 16:
            raise ValueError("clientState must be a secret of at least 16 characters")
        self.client_state = client_state
        self.on_change, self.on_lifecycle = on_change, on_lifecycle
        self.rejected = 0

    def __call__(self, environ, start_response):
        status, body, ctype = self.handle(environ)
        start_response(status, [("Content-Type", ctype), ("Content-Length", str(len(body)))])
        return [body]

    def handle(self, environ) -> tuple[str, bytes, str]:
        if environ.get("REQUEST_METHOD") != "POST":
            return "405 Method Not Allowed", b"", "text/plain"
        path = environ.get("PATH_INFO", "/")
        query = parse_qs(environ.get("QUERY_STRING", ""))
        if "validationToken" in query:
            return "200 OK", query["validationToken"][0].encode(), "text/plain"
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            return "400 Bad Request", b"", "text/plain"
        if length > MAX_BODY:
            return "413 Payload Too Large", b"", "text/plain"
        try:
            payload = json.loads(environ["wsgi.input"].read(length) or b"{}")
            notes = payload["value"]
        except (ValueError, KeyError, TypeError):
            return "400 Bad Request", b"", "text/plain"
        for note in notes if isinstance(notes, list) else []:
            state = note.get("clientState") if isinstance(note, dict) else None
            if not isinstance(state, str) or not hmac.compare_digest(state, self.client_state):
                self.rejected += 1
                continue
            sub = note.get("subscriptionId")
            event = note.get("lifecycleEvent")
            if event or path.endswith("/lifecycle"):
                if self.on_lifecycle:
                    self.on_lifecycle(sub, event or "unknown")
            else:
                self.on_change(sub)
        return "202 Accepted", b"", "text/plain"


def mark_pending(conn, now_fn=lambda: dt.datetime.now(dt.timezone.utc)):
    """on_change for NotificationApp: mark the subscribed library pending."""
    def on_change(subscription_id):
        conn.execute("UPDATE ops.sync_state SET pending_since = coalesce(pending_since, %s) "
                     "WHERE subscription_id = %s", (now_fn(), subscription_id))

    def on_lifecycle(subscription_id, event):
        on_change(subscription_id)
        if event == "subscriptionRemoved":
            conn.execute("UPDATE ops.sync_state SET subscription_id = NULL, subscription_expires_at = NULL "
                         "WHERE subscription_id = %s", (subscription_id,))
    return on_change, on_lifecycle


def keep_subscription(conn, client, drive_id: str, notification_url: str, client_state: str,
                      now: dt.datetime, lifetime: dt.timedelta = DEFAULT_LIFETIME,
                      lifecycle_url: str | None = None) -> str:
    """Create the library's subscription, or renew it when less than 36 hours
    are left. Returns what was done: created, renewed or kept."""
    sub_id, expires = conn.execute(
        "SELECT subscription_id, subscription_expires_at FROM ops.sync_state WHERE drive_id = %s",
        (drive_id,)).fetchone()
    new_expiry = now + lifetime
    if sub_id and expires and expires - now > RENEW_WHEN_LEFT:
        return "kept"
    action = "renewed"
    try:
        if not sub_id or not expires or expires <= now:
            raise GraphError("no live subscription", 404)
        client.renew_subscription(sub_id, new_expiry)
    except GraphError as exc:
        if exc.kind == "auth":
            raise
        created = client.create_subscription(drive_id, notification_url, client_state, new_expiry, lifecycle_url)
        sub_id, action = created["id"], "created"
        # Whatever happened while there was no subscription is found by the delta query.
        conn.execute("UPDATE ops.sync_state SET pending_since = coalesce(pending_since, %s) WHERE drive_id = %s",
                     (now, drive_id))
    conn.execute("UPDATE ops.sync_state SET subscription_id = %s, subscription_expires_at = %s WHERE drive_id = %s",
                 (sub_id, new_expiry, drive_id))
    return action
