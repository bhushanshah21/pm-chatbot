"""Who is signed in to the chat page (component 13).

In Azure the web app runs behind Container Apps built-in authentication
("Easy Auth") with Microsoft Entra ID as the identity provider: the platform
does the OpenID Connect sign-in, rejects anyone it hasn't signed in, strips
any X-MS-* headers a caller sends, and passes the signed-in user to the app in
X-MS-CLIENT-PRINCIPAL (base64 JSON of the token's claims). EasyAuth reads it.
It is only safe behind that platform, which is why serve refuses to read it
on a public port without --behind-easy-auth.

The Entra login (preferred_username, or the UPN or email claim) is what the
access service maps to a Simplifier pmId; the design says Simplifier knows
SSO users "by the same login or email".

DevSignIn is for a laptop and the tests: a page that lists the sample's
people and signs you in as one of them with a signed cookie. It only runs on
localhost.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie

LOGIN_CLAIMS = (
    "preferred_username",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn",
    "upn",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
    "email",
)
NAME_CLAIMS = ("name", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name")
TENANT_CLAIMS = ("http://schemas.microsoft.com/identity/claims/tenantid", "tid")
OID_CLAIMS = ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid")


@dataclass(frozen=True)
class Identity:
    login: str           # lower-cased Entra login or email
    name: str
    oid: str | None = None
    tenant: str | None = None
    via: str = "entra"


class EasyAuth:
    sign_in_url = "/.auth/login/aad?post_login_redirect_uri=/"
    sign_out_url = "/.auth/logout?post_logout_redirect_uri=/"

    def __init__(self, tenant_id: str | None = None):
        """tenant_id: accept only this Entra tenant (the company's), as a
        second check behind the platform's own issuer setting."""
        self.tenant_id = (tenant_id or "").lower() or None

    def __call__(self, environ) -> Identity | None:
        idp = (environ.get("HTTP_X_MS_CLIENT_PRINCIPAL_IDP") or "").lower()
        if idp and idp not in ("aad", "azureactivedirectory"):
            return None
        claims = self._claims(environ.get("HTTP_X_MS_CLIENT_PRINCIPAL"))
        login = next((claims[c] for c in LOGIN_CLAIMS if claims.get(c)), None) \
            or (environ.get("HTTP_X_MS_CLIENT_PRINCIPAL_NAME") or "").strip() or None
        if not login:
            return None
        tenant = next((claims[c] for c in TENANT_CLAIMS if claims.get(c)), None)
        if self.tenant_id and (tenant or "").lower() != self.tenant_id:
            return None
        name = next((claims[c] for c in NAME_CLAIMS if claims.get(c)), None) or login
        oid = next((claims[c] for c in OID_CLAIMS if claims.get(c)), None)
        return Identity(login.strip().lower(), name.strip(), oid, tenant)

    @staticmethod
    def _claims(header: str | None) -> dict[str, str]:
        if not header:
            return {}
        try:
            data = json.loads(base64.b64decode(header + "=" * (-len(header) % 4)))
        except (ValueError, binascii.Error):
            return {}
        out: dict[str, str] = {}
        for c in data.get("claims") or []:
            if isinstance(c, dict) and isinstance(c.get("typ"), str) and isinstance(c.get("val"), str):
                out.setdefault(c["typ"], c["val"])
        return out


def principal_header(login: str, name: str, tenant: str | None = None, oid: str | None = None) -> str:
    """What Easy Auth would send for this user (tests and the demo)."""
    claims = [{"typ": "preferred_username", "val": login}, {"typ": "name", "val": name}]
    if tenant:
        claims.append({"typ": "http://schemas.microsoft.com/identity/claims/tenantid", "val": tenant})
    if oid:
        claims.append({"typ": "http://schemas.microsoft.com/identity/claims/objectidentifier", "val": oid})
    body = {"auth_typ": "aad", "claims": claims, "name_typ": "name",
            "role_typ": "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"}
    return base64.b64encode(json.dumps(body).encode()).decode()


class DevSignIn:
    """Local only: pick a sample person; a signed cookie remembers the choice."""

    cookie = "pm_dev_user"
    sign_in_url = "/dev/sign-in"
    sign_out_url = "/dev/sign-out"
    max_age_s = 12 * 3600

    def __init__(self, secret: bytes, people: dict[str, str]):
        """people: {login: display name}."""
        self.secret, self.people = secret, {k.lower(): v for k, v in people.items()}

    def _sign(self, login: str, issued: int) -> str:
        mac = hmac.new(self.secret, f"dev|{login}|{issued}".encode(), hashlib.sha256).hexdigest()
        return f"{login}|{issued}|{mac}"

    def cookie_header(self, login: str) -> tuple[str, str]:
        value = self._sign(login.lower(), int(time.time()))
        return ("Set-Cookie", f"{self.cookie}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={self.max_age_s}")

    def clear_header(self) -> tuple[str, str]:
        return ("Set-Cookie", f"{self.cookie}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")

    def __call__(self, environ) -> Identity | None:
        jar = SimpleCookie()
        try:
            jar.load(environ.get("HTTP_COOKIE") or "")
        except Exception:
            return None
        morsel = jar.get(self.cookie)
        if not morsel or morsel.value.count("|") != 2:
            return None
        login, issued, _ = morsel.value.split("|")
        try:
            issued_i = int(issued)
        except ValueError:
            return None
        if not hmac.compare_digest(self._sign(login, issued_i), morsel.value):
            return None
        if time.time() - issued_i > self.max_age_s:
            return None
        # Any login may be typed in dev mode (to try an unmapped one); the sample's get their names.
        return Identity(login, self.people.get(login, login), via="dev")
