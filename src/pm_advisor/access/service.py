"""The Simplifier access service (component 11): which projects a signed-in
person may see, and whether they may open one cited PDF.

    service = AccessService(SimplifierClient(config), TableResolver(...), PgSnapshotStore(connect))
    acc = service.allowed("priya.raman@summitpeak.example")   # an AccessList, as the chatbot expects
    service.can_open("priya.raman@summitpeak.example", "PRJ-2401")

How a list is decided, per the design's "Enforcing access at question time":

  * The person's Entra login maps to a Simplifier pmId (PmIdResolver; the
    mapping method is still open with the Simplifier team). A login with no
    pmId gets no projects and a clear message, never a guess.
  * assigned-projects-by-PM/{pmId} gives the list. A list is reused for 15
    minutes, so removals in Simplifier take effect within 15 minutes, or at
    once when Simplifier calls forget() through the web app's refresh
    endpoint.
  * Every successful fetch is saved (pm.access_snapshots). When Simplifier is
    down, slow or answers with something unusable, the newest saved list is
    used and the chatbot says how old it is. Past 8 hours the chatbot stops
    answering (ChatService checks AccessList.age against MAX_AGE). With no
    saved list at all, problem="unavailable".
  * Opening a cited PDF also asks user-have-access-to-project/{projectId}
    and needs the person's pmId in that answer. If Simplifier can't be asked,
    the PDF isn't opened: the design issues the link "only after
    user-have-access-to-project confirms the user".

Logins are compared lower-cased. Nothing here logs question text.
allowed and can_open are spans (access.allowed, access.can_open) in the
question's trace, with each Simplifier call under them (pm_advisor.ops.tracing).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from dataclasses import dataclass

from pm_advisor.access.simplifier import PmIdResolver, SimplifierClient, SimplifierError, SimplifierUnavailable
from pm_advisor.access.store import Snapshot, SnapshotStore
from pm_advisor.chat.access import MAX_AGE, AccessList
from pm_advisor.ops.tracing import set_attributes, span

log = logging.getLogger("pm_advisor.access")

LIST_TTL = dt.timedelta(minutes=15)       # the design's cache, accepted as the delay for removals
RETRY_AFTER = dt.timedelta(seconds=60)    # while Simplifier is down, ask again at most once a minute per user
PM_ID_TTL = dt.timedelta(hours=8)         # "once per sign-in"; reused past this only while Simplifier is down
UNMAPPED_TTL = dt.timedelta(minutes=5)    # a newly linked account works within 5 minutes
CHECK_TTL = dt.timedelta(minutes=5)       # user-have-access-to-project answers

# Same rule as the CHECK on pm.projects.project_id (and db.session).
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Decision:
    ok: bool
    reason: str          # "ok", "not_assigned", "not_confirmed", "unavailable", "unmapped"


def _key(login: str) -> str:
    return (login or "").strip().lower()


class AccessService:
    def __init__(self, client: SimplifierClient, resolver: PmIdResolver, store: SnapshotStore, clock=None,
                 list_ttl: dt.timedelta = LIST_TTL, max_age: dt.timedelta = MAX_AGE):
        self.client, self.resolver, self.store = client, resolver, store
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.list_ttl, self.max_age = list_ttl, max_age
        self._lock = threading.Lock()
        self._lists: dict[str, tuple[AccessList, dt.datetime]] = {}     # login -> (list, reuse until)
        self._pm_ids: dict[str, tuple[str | None, dt.datetime]] = {}    # login -> (pmId, looked up at)
        self._checks: dict[str, tuple[frozenset[str], dt.datetime]] = {}  # project -> (pmIds, asked at)
        self.unmapped: dict[str, dt.datetime] = {}                       # login -> first seen (daily list)

    # -- the chatbot's AccessSource ---------------------------------------------------

    def allowed(self, user_id: str) -> AccessList:
        login, now = _key(user_id), self.clock()
        with span("access.allowed", **{"enduser.id": login}) as s:
            with self._lock:
                hit = self._lists.get(login)
            cached = bool(hit and now < hit[1])
            if cached:
                acc = hit[0]
            else:
                acc, reuse_for = self._fetch(login, now)
                with self._lock:
                    self._lists[login] = (acc, now + reuse_for)
            set_attributes(s, **{"pm.access.cached": cached, "pm.access.source": acc.source,
                                 "pm.access.projects": len(acc.projects), "pm.access.problem": acc.problem,
                                 "pm.access.age_s": int(acc.age(now).total_seconds())})
            return acc

    def _fetch(self, login: str, now: dt.datetime) -> tuple[AccessList, dt.timedelta]:
        if not login:
            return AccessList(login, [], now, "Simplifier", problem="unmapped"), dt.timedelta(0)
        try:
            pm_id = self._pm_id(login, now)
            if pm_id is None:
                with self._lock:
                    self.unmapped.setdefault(login, now)
                log.warning("access unmapped login=%s", login)
                return AccessList(login, [], now, "Simplifier", problem="unmapped"), UNMAPPED_TTL
            projects = self._clean(self.client.assigned_projects(pm_id), login)
        except SimplifierError as e:
            # Unavailable or an answer we can't use: either way, the saved list.
            log.warning("access simplifier_failed login=%s error=%s", login, e)
            return self._saved(login, now), RETRY_AFTER
        try:
            self.store.save(Snapshot(login, tuple(projects), now))
        except Exception:
            # Still answer from the fresh list; the saved copy only matters during an outage.
            log.exception("access snapshot_save_failed login=%s", login)
        log.info("access fetched login=%s pm_id=%s projects=%d", login, pm_id, len(projects))
        return AccessList(login, projects, now, "Simplifier"), self.list_ttl

    def _saved(self, login: str, now: dt.datetime) -> AccessList:
        try:
            snap = self.store.latest(login)
        except Exception:
            log.exception("access snapshot_read_failed login=%s", login)
            snap = None
        if snap is None:
            return AccessList(login, [], now, "none", problem="unavailable")
        age = now - snap.fetched_at
        log.warning("access using_saved_list login=%s age_min=%d over_cap=%s",
                    login, age.total_seconds() // 60, age > self.max_age)
        return AccessList(login, list(snap.projects), snap.fetched_at, "saved list")

    def _pm_id(self, login: str, now: dt.datetime) -> str | None:
        with self._lock:
            hit = self._pm_ids.get(login)
        ttl = UNMAPPED_TTL if hit and hit[0] is None else PM_ID_TTL
        if hit and now - hit[1] < ttl:
            return hit[0]
        try:
            pm_id = self.resolver.pm_id(login)
        except SimplifierUnavailable:
            if hit and hit[0]:
                return hit[0]          # an older lookup is fine while Simplifier is down
            raise
        with self._lock:
            self._pm_ids[login] = (pm_id, now)
            if pm_id:
                self.unmapped.pop(login, None)
        return pm_id

    @staticmethod
    def _clean(projects: list[str], login: str) -> list[str]:
        good = sorted({p for p in projects if PROJECT_ID_RE.match(p)})
        if len(good) != len(set(projects)):
            log.warning("access dropped_bad_project_ids login=%s count=%d", login, len(set(projects)) - len(good))
        return good

    # -- opening a cited PDF ------------------------------------------------------------

    def can_open(self, user_id: str, project_id: str) -> Decision:
        with span("access.can_open", **{"enduser.id": _key(user_id), "pm.project": project_id}) as s:
            decision = self._can_open(user_id, project_id)
            set_attributes(s, **{"pm.access.ok": decision.ok, "pm.access.reason": decision.reason})
            return decision

    def _can_open(self, user_id: str, project_id: str) -> Decision:
        login, now = _key(user_id), self.clock()
        acc = self.allowed(login)
        if acc.problem == "unmapped":
            return Decision(False, "unmapped")
        if acc.problem or acc.age(now) > self.max_age:
            return Decision(False, "unavailable")
        if project_id not in acc.projects:
            return Decision(False, "not_assigned")
        try:
            pm_id = self._pm_id(login, now)
            users = self._users(project_id, now)
        except SimplifierError as e:
            log.warning("access open_check_failed login=%s project=%s error=%s", login, project_id, e)
            return Decision(False, "unavailable")
        if pm_id and pm_id.lower() in users:
            return Decision(True, "ok")
        log.warning("access open_denied login=%s project=%s", login, project_id)
        return Decision(False, "not_confirmed")

    def _users(self, project_id: str, now: dt.datetime) -> frozenset[str]:
        with self._lock:
            hit = self._checks.get(project_id)
        if hit and now - hit[1] < CHECK_TTL:
            return hit[0]
        users = frozenset(u.lower() for u in self.client.users_with_access(project_id))
        with self._lock:
            self._checks[project_id] = (users, now)
        return users

    # -- Simplifier tells us something changed ---------------------------------------------

    def forget(self, user_id: str | None = None) -> None:
        """Drop cached answers (one person's, or everyone's) so the next
        question asks Simplifier again. Saved lists stay: they are only used
        when Simplifier can't be reached."""
        with self._lock:
            if user_id is None:
                self._lists.clear()
                self._pm_ids.clear()
                self._checks.clear()
            else:
                login = _key(user_id)
                self._lists.pop(login, None)
                self._pm_ids.pop(login, None)
                self._checks.clear()

    def unmapped_logins(self) -> list[tuple[str, dt.datetime]]:
        """Sign-ins seen with no pmId since this process started (for the daily list)."""
        with self._lock:
            return sorted(self.unmapped.items())
