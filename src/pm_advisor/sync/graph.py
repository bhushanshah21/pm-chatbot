"""Microsoft Graph, for one SharePoint document library. Standard library only.

    tokens = ManagedIdentityToken()            # in Azure Container Apps
    client = GraphClient(tokens)
    drive_id = client.drive_id(site_id, "Project PDFs")
    source = GraphDrive(client, drive_id)       # what the sync engine reads
    for page in source.delta(saved_delta_link): ...

Access: the pipeline reads the library with an app-only token that has
Sites.Selected, granted read on that one site by the Microsoft 365 admin. The
token can come from the pipeline's managed identity (Graph app roles can be
granted to a managed identity, so there is no certificate to expire), or
from an app registration with a client secret. A certificate credential
needs a JWT signing library and is left for when one is chosen.

Errors: 401 or 403 raises GraphAuthError at once (the ops alert says the
certificate or the grant needs attention). 429 and 503 honor Retry-After and
retry up to max_retries times with exponential backoff and jitter; other 5xx
and network errors retry the same way. 410 on a delta link raises
DeltaExpired, and the engine starts over with a full listing.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from pm_advisor.sync.items import DeltaExpired, DeltaPage, DriveItem

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPE = "https://graph.microsoft.com/.default"
DELTA_SELECT = ("id,name,parentReference,file,folder,root,deleted,size,eTag,cTag,"
                "lastModifiedDateTime")


class GraphError(Exception):
    def __init__(self, message: str, status: int | None = None, kind: str = "other"):
        super().__init__(message)
        self.status = status
        self.kind = kind          # auth, throttled, transient, other (ops.sync_state.last_error_kind)


class GraphAuthError(GraphError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message, status, "auth")


# -- tokens -------------------------------------------------------------------

@dataclass
class _Cached:
    token: str
    expires: float


class StaticToken:
    """A token handed in from outside (tests, or a token from az cli)."""

    def __init__(self, token: str):
        self._token = token

    def __call__(self) -> str:
        return self._token


class ClientSecretToken:
    """App registration with a client secret: the OAuth client credentials flow."""

    def __init__(self, tenant_id: str, client_id: str, client_secret: str,
                 authority: str = "https://login.microsoftonline.com", scope: str = SCOPE, timeout: float = 30):
        self.url = f"{authority.rstrip('/')}/{tenant_id}/oauth2/v2.0/token"
        self.form = {"client_id": client_id, "client_secret": client_secret,
                     "grant_type": "client_credentials", "scope": scope}
        self.timeout = timeout
        self._cached: _Cached | None = None

    def __call__(self) -> str:
        if self._cached and self._cached.expires > time.time() + 300:
            return self._cached.token
        data = urllib.parse.urlencode(self.form).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, data=data), timeout=self.timeout) as r:
                body = json.load(r)
        except urllib.error.HTTPError as exc:
            raise GraphAuthError(f"token request refused ({exc.code})", exc.code) from None
        self._cached = _Cached(body["access_token"], time.time() + int(body.get("expires_in", 3600)))
        return self._cached.token


class ManagedIdentityToken:
    """The workload's managed identity, through the endpoint Azure Container
    Apps (and App Service) put in IDENTITY_ENDPOINT and IDENTITY_HEADER."""

    def __init__(self, client_id: str | None = None, resource: str = "https://graph.microsoft.com",
                 endpoint: str | None = None, header: str | None = None, timeout: float = 30):
        self.endpoint = endpoint or os.environ.get("IDENTITY_ENDPOINT")
        self.header = header or os.environ.get("IDENTITY_HEADER")
        if not (self.endpoint and self.header):
            raise GraphAuthError("no managed identity endpoint (IDENTITY_ENDPOINT, IDENTITY_HEADER)")
        self.params = {"resource": resource, "api-version": "2019-08-01"}
        client_id = client_id or os.environ.get("AZURE_CLIENT_ID")
        if client_id:
            self.params["client_id"] = client_id
        self.timeout = timeout
        self._cached: _Cached | None = None

    def __call__(self) -> str:
        if self._cached and self._cached.expires > time.time() + 300:
            return self._cached.token
        url = f"{self.endpoint}?{urllib.parse.urlencode(self.params)}"
        req = urllib.request.Request(url, headers={"X-IDENTITY-HEADER": self.header})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = json.load(r)
        except urllib.error.HTTPError as exc:
            raise GraphAuthError(f"managed identity token refused ({exc.code})", exc.code) from None
        self._cached = _Cached(body["access_token"], float(body.get("expires_on") or time.time() + 3600))
        return self._cached.token


# -- client -------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_DEFAULT = urllib.request.build_opener()
_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)


class GraphClient:
    def __init__(self, token, base_url: str = GRAPH, max_retries: int = 5, sleep=time.sleep,
                 timeout: float = 60, max_backoff: float = 60):
        self.token, self.base = token, base_url.rstrip("/")
        self.max_retries, self.sleep, self.timeout, self.max_backoff = max_retries, sleep, timeout, max_backoff
        self.requests = 0
        self.throttled = 0

    def _url(self, path_or_url: str) -> str:
        return path_or_url if path_or_url.startswith("http") else self.base + path_or_url

    def request(self, method: str, path_or_url: str, body: dict | None = None, raw: bool = False,
                redirect: bool = False):
        """One Graph call with retries. With redirect=True a 302 is not
        followed: its Location is returned (raw bytes if there was none)."""
        url = self._url(path_or_url)
        data = None if body is None else json.dumps(body).encode()
        for attempt in range(self.max_retries + 1):
            headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            self.requests += 1
            try:
                with (_NO_REDIRECT if redirect else _DEFAULT).open(req, timeout=self.timeout) as r:
                    payload = r.read()
                    if raw or redirect:
                        return payload
                    return json.loads(payload) if payload else None
            except urllib.error.HTTPError as exc:
                status = exc.code
                if redirect and status in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                    return exc.headers["Location"]
                detail = _error_text(exc)
                if status in (401, 403):
                    raise GraphAuthError(f"Graph refused access ({status}): {detail}", status) from None
                if status == 410:
                    raise DeltaExpired(detail) from None
                if status in (429, 503) or 500 <= status < 600:
                    if status == 429:
                        self.throttled += 1
                    if attempt == self.max_retries:
                        kind = "throttled" if status == 429 else "transient"
                        raise GraphError(f"Graph {status} after {attempt + 1} tries: {detail}", status, kind) from None
                    self.sleep(self._wait(exc.headers.get("Retry-After"), attempt))
                    continue
                raise GraphError(f"Graph {status}: {detail}", status) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == self.max_retries:
                    raise GraphError(f"Graph unreachable: {exc}", None, "transient") from None
                self.sleep(self._wait(None, attempt))
        raise AssertionError("unreachable")

    def _wait(self, retry_after: str | None, attempt: int) -> float:
        if retry_after:
            try:
                return min(float(retry_after), self.max_backoff * 5)
            except ValueError:
                pass
        return min(self.max_backoff, 2 ** attempt) * (0.5 + random.random() / 2)

    # -- calls the sync uses ----------------------------------------------

    def drive_id(self, site_id: str, library: str) -> str:
        drives = self.request("GET", f"/sites/{site_id}/drives")["value"]
        for d in drives:
            if d.get("name") == library:
                return d["id"]
        raise GraphError(f"no document library named {library!r} on the site "
                         f"(found {', '.join(d.get('name', '?') for d in drives)})")

    def delta(self, drive_id: str, delta_link: str | None):
        url = delta_link or f"/drives/{drive_id}/root/delta?$select={DELTA_SELECT}"
        while True:
            body = self.request("GET", url)
            page = DeltaPage([DriveItem.from_graph(o) for o in body.get("value", [])],
                             next_link=body.get("@odata.nextLink"), delta_link=body.get("@odata.deltaLink"))
            yield page
            if page.next_link:
                url = page.next_link
            else:
                return

    def download(self, drive_id: str, item_id: str) -> bytes:
        """Graph answers 302 with a short-lived, pre-authenticated URL. That URL
        is fetched without the Graph token, as Graph's docs ask."""
        location = self.request("GET", f"/drives/{drive_id}/items/{item_id}/content", redirect=True)
        if isinstance(location, bytes):     # served directly, no redirect
            return location
        for attempt in range(self.max_retries + 1):
            try:
                with urllib.request.urlopen(urllib.request.Request(location), timeout=self.timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 503) or 500 <= exc.code < 600:
                    if attempt < self.max_retries:
                        self.sleep(self._wait(exc.headers.get("Retry-After"), attempt))
                        continue
                raise GraphError(f"download failed ({exc.code})", exc.code,
                                 "throttled" if exc.code == 429 else "transient") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == self.max_retries:
                    raise GraphError(f"download failed: {exc}", None, "transient") from None
                self.sleep(self._wait(None, attempt))
        raise AssertionError("unreachable")

    def create_subscription(self, drive_id: str, notification_url: str, client_state: str,
                            expires: dt.datetime, lifecycle_url: str | None = None) -> dict:
        body = {"changeType": "updated", "notificationUrl": notification_url,
                "resource": f"/drives/{drive_id}/root", "clientState": client_state,
                "expirationDateTime": _iso(expires)}
        if lifecycle_url:
            body["lifecycleNotificationUrl"] = lifecycle_url
        return self.request("POST", "/subscriptions", body)

    def renew_subscription(self, subscription_id: str, expires: dt.datetime) -> dict:
        return self.request("PATCH", f"/subscriptions/{subscription_id}", {"expirationDateTime": _iso(expires)})


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(exc.read() or b"{}")
        err = body.get("error") or {}
        return f"{err.get('code', '')} {err.get('message', '')}".strip() or exc.reason
    except (ValueError, AttributeError):
        return str(exc.reason)


class GraphDrive:
    """One library as the sync engine sees it."""

    def __init__(self, client: GraphClient, drive_id: str):
        self.client, self.drive_id = client, drive_id

    def delta(self, delta_link: str | None):
        return self.client.delta(self.drive_id, delta_link)

    def download(self, item_id: str) -> bytes:
        return self.client.download(self.drive_id, item_id)
