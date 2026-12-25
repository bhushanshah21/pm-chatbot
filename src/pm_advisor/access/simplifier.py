"""A read-only client for Simplifier's REST Client API (component 11).

Simplifier owns who may see which project. The design names two read
endpoints on the company's own Simplifier instance:

    GET assigned-projects-by-PM/{pmId}            project IDs assigned to that PM
    GET user-have-access-to-project/{projectId}   who has access to that project

and one that is still to be confirmed with the Simplifier team: how a
person's sign-in (their Entra login or email) maps to the pmId the first
endpoint expects. So the mapping is pluggable (see PmIdResolver below) and
the response parsing is forgiving: a bare JSON list, or a list wrapped in a
"result"/"data"/"value"/"items" object, of strings or of objects carrying the
ID under a configurable field name.

The client signs in as a dedicated read-only service user: the token goes in
the SimplifierToken header and the optional API key in SimplifierApiKey, both
read from Azure Key Vault at deploy time (environment variables here). Both
the header names and the endpoint paths are settings, so the real hookup is
configuration, not code, once the Simplifier team confirms them.

Every call has a short timeout. A timeout, a connection error or a 5xx answer
raises SimplifierUnavailable, which the access service treats as "Simplifier
is down" (fall back to the saved list). A 404 for a pmId means "no projects".
Any other error raises SimplifierError.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from pm_advisor.ops.tracing import SpanKind, set_attributes, span

DEFAULT_TIMEOUT_S = 3.0
LIST_KEYS = ("result", "results", "data", "value", "items", "projects", "users")
PROJECT_FIELDS = ("projectId", "project_id", "projectNumber", "project_number", "ProjectID", "id")
PM_FIELDS = ("pmId", "pm_id", "PMID", "userId", "user_id", "login", "id")


class SimplifierError(RuntimeError):
    """Simplifier answered, but not with something we can use."""


class SimplifierUnavailable(SimplifierError):
    """Simplifier is down, slow or erroring: use the saved list."""


@dataclass
class SimplifierConfig:
    base_url: str                                   # e.g. https://<instance>/client/2.0/  (to confirm)
    token: str | None = None
    api_key: str | None = None
    token_header: str = "SimplifierToken"
    api_key_header: str = "SimplifierApiKey"
    assigned_projects_path: str = "assigned-projects-by-PM/{pmId}"
    project_access_path: str = "user-have-access-to-project/{projectId}"
    pm_id_lookup_path: str | None = None            # e.g. "pm-id-by-login/{login}" once Simplifier names one
    project_list_path: str | None = None            # "a list of all projects (to confirm)"
    project_field: str | None = None                # field holding the project ID, when answers are objects
    pm_field: str | None = None                     # field holding the pmId, when answers are objects
    timeout_s: float = DEFAULT_TIMEOUT_S
    extra_headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env) -> "SimplifierConfig":
        """PM_ADVISOR_SIMPLIFIER_URL, _TOKEN, _API_KEY and optional overrides."""
        def get(name, default=None):
            return env.get("PM_ADVISOR_SIMPLIFIER_" + name) or default
        url = get("URL")
        if not url:
            raise SimplifierError("set PM_ADVISOR_SIMPLIFIER_URL to the Simplifier REST Client API base URL")
        return cls(base_url=url, token=get("TOKEN"), api_key=get("API_KEY"),
                   token_header=get("TOKEN_HEADER", "SimplifierToken"),
                   api_key_header=get("API_KEY_HEADER", "SimplifierApiKey"),
                   assigned_projects_path=get("ASSIGNED_PROJECTS_PATH", "assigned-projects-by-PM/{pmId}"),
                   project_access_path=get("PROJECT_ACCESS_PATH", "user-have-access-to-project/{projectId}"),
                   pm_id_lookup_path=get("PM_ID_LOOKUP_PATH"), project_list_path=get("PROJECT_LIST_PATH"),
                   project_field=get("PROJECT_FIELD"), pm_field=get("PM_FIELD"),
                   timeout_s=float(get("TIMEOUT_S", DEFAULT_TIMEOUT_S)))


def _ids(payload, fields: tuple[str, ...], preferred: str | None) -> list[str]:
    """A list of IDs out of whatever shape the endpoint answers with."""
    if isinstance(payload, dict):
        for key in LIST_KEYS:
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            raise SimplifierError(f"expected a list, got an object with keys {sorted(payload)[:8]}")
    if not isinstance(payload, list):
        raise SimplifierError(f"expected a list, got {type(payload).__name__}")
    out: list[str] = []
    for item in payload:
        if isinstance(item, (str, int)):
            out.append(str(item))
            continue
        if isinstance(item, dict):
            for key in ((preferred,) if preferred else ()) + fields:
                if key and item.get(key) not in (None, ""):
                    out.append(str(item[key]))
                    break
            else:
                raise SimplifierError(f"no ID field in an item with keys {sorted(item)[:8]}")
            continue
        raise SimplifierError(f"unexpected item {type(item).__name__}")
    return sorted({x.strip() for x in out if x.strip()})


class SimplifierClient:
    def __init__(self, config: SimplifierConfig, opener=None):
        self.config = config
        self.opener = opener or urllib.request.build_opener()
        self.base = config.base_url if config.base_url.endswith("/") else config.base_url + "/"

    def _get(self, path_template: str, **params):
        # The template, not the URL: the URL holds a login or pmId.
        with span(f"simplifier GET {path_template}", kind=SpanKind.CLIENT,
                  **{"http.request.method": "GET", "url.template": path_template,
                     "server.address": urllib.parse.urlsplit(self.base).hostname}) as s:
            return self._get_in_span(s, path_template, **params)

    def _get_in_span(self, s, path_template: str, **params):
        path = path_template.format(**{k: urllib.parse.quote(str(v), safe="") for k, v in params.items()})
        url = urllib.parse.urljoin(self.base, path)
        headers = {"Accept": "application/json", **self.config.extra_headers}
        if self.config.token:
            headers[self.config.token_header] = self.config.token
        if self.config.api_key:
            headers[self.config.api_key_header] = self.config.api_key
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self.opener.open(req, timeout=self.config.timeout_s) as resp:
                body = resp.read(2_000_000)
                set_attributes(s, **{"http.response.status_code": getattr(resp, "status", None)})
        except urllib.error.HTTPError as e:
            set_attributes(s, **{"http.response.status_code": e.code})
            if e.code == 404:
                return None
            if e.code >= 500 or e.code in (408, 429):
                raise SimplifierUnavailable(f"Simplifier answered {e.code} for {path_template}") from None
            raise SimplifierError(f"Simplifier answered {e.code} for {path_template}") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise SimplifierUnavailable(f"Simplifier unreachable: {type(e).__name__}") from None
        try:
            return json.loads(body)
        except ValueError:
            raise SimplifierError(f"Simplifier answered with something other than JSON for {path_template}") from None

    def assigned_projects(self, pm_id: str) -> list[str]:
        payload = self._get(self.config.assigned_projects_path, pmId=pm_id)
        return [] if payload is None else _ids(payload, PROJECT_FIELDS, self.config.project_field)

    def users_with_access(self, project_id: str) -> list[str]:
        payload = self._get(self.config.project_access_path, projectId=project_id)
        return [] if payload is None else _ids(payload, PM_FIELDS, self.config.pm_field)

    def pm_id_for_login(self, login: str) -> str | None:
        if not self.config.pm_id_lookup_path:
            raise SimplifierError("no pmId lookup endpoint configured")
        payload = self._get(self.config.pm_id_lookup_path, login=login)
        if payload is None:
            return None
        if isinstance(payload, (str, int)):
            return str(payload).strip() or None
        ids = _ids(payload if isinstance(payload, list) else [payload], PM_FIELDS, self.config.pm_field)
        if len(ids) > 1:
            raise SimplifierError("more than one pmId for one login")
        return ids[0] if ids else None


# -- login -> pmId --------------------------------------------------------------------

class PmIdResolver(Protocol):
    def pm_id(self, login: str) -> str | None: ...


class TableResolver:
    """A fixed login -> pmId table (case-insensitive logins). The sample's
    table comes from manifest.json; in production this could be a table the
    Simplifier team exports, if they have no lookup endpoint."""

    def __init__(self, table: dict[str, str]):
        self.table = {k.strip().lower(): v for k, v in table.items()}

    def pm_id(self, login: str) -> str | None:
        return self.table.get(login.strip().lower())


class SameAsLoginResolver:
    """Simplifier's pmId is the login itself (one possible answer from the Simplifier team)."""

    def __init__(self, lowercase: bool = True):
        self.lowercase = lowercase

    def pm_id(self, login: str) -> str | None:
        login = login.strip()
        return (login.lower() if self.lowercase else login) or None


class EndpointResolver:
    """Ask Simplifier's lookup endpoint (SimplifierConfig.pm_id_lookup_path)."""

    def __init__(self, client: SimplifierClient):
        self.client = client

    def pm_id(self, login: str) -> str | None:
        return self.client.pm_id_for_login(login.strip())
