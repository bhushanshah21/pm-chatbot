"""Step 7, component 11: the Simplifier access service against the stand-in
Simplifier (a real HTTP server on localhost), no database.

What the design asks of it: each PM gets exactly their Simplifier projects;
a login with no pmId gets nothing and a clear reason; every good fetch is
saved; with Simplifier switched off the saved list is used and its age is
reported; past 8 hours the list is too old to answer from; a cited PDF opens
only once user-have-access-to-project confirms the person.
"""

import datetime as dt
import json

import pytest

from pm_advisor.access.fake import API_KEY, TOKEN, FakeSimplifier, sample_directory
from pm_advisor.access.service import LIST_TTL, RETRY_AFTER, UNMAPPED_TTL, AccessService
from pm_advisor.access.simplifier import (EndpointResolver, SameAsLoginResolver, SimplifierClient,
                                          SimplifierConfig, SimplifierError, SimplifierUnavailable,
                                          TableResolver, _ids)
from pm_advisor.access.store import KEEP, MemorySnapshotStore, Snapshot
from pm_advisor.chat.access import MAX_AGE

ACCESS, LOGINS, NAMES, PROJECTS = sample_directory()
PRIYA, MARCUS, DANA, HELENA = (f"{n}@summitpeak.example" for n in
                               ("priya.raman", "marcus.ellery", "dana.whitfield", "helena.brooks"))
START = dt.datetime(2026, 12, 25, 17, 0, tzinfo=dt.timezone.utc)


class Clock:
    def __init__(self, t=START):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += dt.timedelta(**kw)


@pytest.fixture
def fake():
    f = FakeSimplifier().start()
    yield f
    f.stop()


def client_for(fake, **kw):
    return SimplifierClient(SimplifierConfig(fake.url, token=TOKEN, api_key=API_KEY,
                                             pm_id_lookup_path="pm-id-by-login/{login}", timeout_s=0.5, **kw))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def service(fake, clock):
    c = client_for(fake)
    return AccessService(c, EndpointResolver(c), MemorySnapshotStore(), clock=clock)


# -- the client ----------------------------------------------------------------------------

def test_client_reads_both_endpoints_with_the_service_users_credentials(fake):
    c = client_for(fake)
    assert c.assigned_projects("PM-104") == ["PRJ-2401", "PRJ-2403"]
    assert c.users_with_access("PRJ-2402") == ["PM-117", "PX-201"]
    assert c.pm_id_for_login("Priya.Raman@SummitPeak.example") == "PM-104"
    assert c.pm_id_for_login("nobody@summitpeak.example") is None
    assert c.assigned_projects("PM-999") == []                       # 404: no projects
    assert all(p.startswith(("/assigned", "/user-have", "/pm-id")) for p in fake.requests)


def test_wrong_credentials_are_an_error_not_an_outage(fake):
    bad = SimplifierClient(SimplifierConfig(fake.url, token="wrong", api_key=API_KEY))
    with pytest.raises(SimplifierError) as e:
        bad.assigned_projects("PM-104")
    assert not isinstance(e.value, SimplifierUnavailable)


def test_down_and_slow_are_outages(fake):
    c = client_for(fake)
    fake.slow_down(1.5)
    with pytest.raises(SimplifierUnavailable):
        c.assigned_projects("PM-104")
    fake.slow_down(0)
    fake.switch_off()
    with pytest.raises(SimplifierUnavailable):
        c.assigned_projects("PM-104")


@pytest.mark.parametrize("payload, preferred, expected", [
    (["PRJ-2403", "PRJ-2401", "PRJ-2401"], None, ["PRJ-2401", "PRJ-2403"]),
    ({"result": ["PRJ-2401"]}, None, ["PRJ-2401"]),
    ({"data": [{"projectId": "PRJ-2401", "name": "x"}]}, None, ["PRJ-2401"]),
    ([{"ProjectNo": "PRJ-2405"}], "ProjectNo", ["PRJ-2405"]),
    ([{"project_number": "PRJ-2402"}, {"id": 7}], None, ["7", "PRJ-2402"]),
    ([], None, []),
])
def test_answer_shapes_the_client_accepts(payload, preferred, expected):
    from pm_advisor.access.simplifier import PROJECT_FIELDS
    assert _ids(payload, PROJECT_FIELDS, preferred) == expected


@pytest.mark.parametrize("payload", [{"unexpected": 1}, "PRJ-2401", [{"name": "no id"}], [["nested"]]])
def test_answer_shapes_the_client_refuses(payload):
    from pm_advisor.access.simplifier import PROJECT_FIELDS
    with pytest.raises(SimplifierError):
        _ids(payload, PROJECT_FIELDS, None)


def test_resolvers():
    assert TableResolver({"Priya.Raman@x.com": "PM-104"}).pm_id(" priya.raman@x.com ") == "PM-104"
    assert TableResolver({}).pm_id("a@x.com") is None
    assert SameAsLoginResolver().pm_id("Priya@X.com") == "priya@x.com"


def test_config_from_env():
    cfg = SimplifierConfig.from_env({"PM_ADVISOR_SIMPLIFIER_URL": "https://simplifier.example/client/2.0",
                                     "PM_ADVISOR_SIMPLIFIER_TOKEN": "t", "PM_ADVISOR_SIMPLIFIER_API_KEY": "k",
                                     "PM_ADVISOR_SIMPLIFIER_PROJECT_FIELD": "ProjectNo"})
    assert (cfg.token, cfg.api_key, cfg.project_field, cfg.assigned_projects_path) == \
        ("t", "k", "ProjectNo", "assigned-projects-by-PM/{pmId}")
    with pytest.raises(SimplifierError):
        SimplifierConfig.from_env({})


# -- which projects each person gets ----------------------------------------------------------

def test_every_sample_person_gets_exactly_their_simplifier_projects(service):
    want = {PRIYA: ACCESS["PM-104"], MARCUS: ACCESS["PM-117"], DANA: ACCESS["PM-122"], HELENA: ACCESS["PX-201"]}
    for login, projects in want.items():
        acc = service.allowed(login.upper())              # logins compare case-insensitively
        assert acc.projects == sorted(projects) and acc.problem is None and acc.source == "Simplifier"
    assert service.allowed(HELENA).projects == sorted(PROJECTS)   # the executive sees all five


def test_a_login_with_no_pmid_gets_nothing_and_a_reason(service, fake, clock):
    acc = service.allowed("new.hire@summitpeak.example")
    assert (acc.projects, acc.problem) == ([], "unmapped")
    assert [u for u, _ in service.unmapped_logins()] == ["new.hire@summitpeak.example"]
    # Linked in Simplifier: works within 5 minutes, and leaves the unmapped list.
    fake.logins["new.hire@summitpeak.example"] = "PM-122"
    clock.advance(seconds=UNMAPPED_TTL.total_seconds() + 1)
    assert service.allowed("new.hire@summitpeak.example").projects == ["PRJ-2404"]
    assert service.unmapped_logins() == []


def test_project_ids_that_could_not_be_a_project_are_dropped(fake, clock):
    fake.access["PM-104"] = ["PRJ-2401", "PRJ-2403,PRJ-2402", "' OR 1=1 --"]
    c = client_for(fake)
    acc = AccessService(c, EndpointResolver(c), MemorySnapshotStore(), clock=clock).allowed(PRIYA)
    assert acc.projects == ["PRJ-2401"]


def test_a_list_is_reused_for_15_minutes_and_forget_makes_a_removal_immediate(service, fake, clock):
    assert service.allowed(PRIYA).projects == ["PRJ-2401", "PRJ-2403"]
    fake.access["PM-104"] = ["PRJ-2401"]                       # removed from PRJ-2403 in Simplifier
    clock.advance(minutes=14)
    assert service.allowed(PRIYA).projects == ["PRJ-2401", "PRJ-2403"]   # the accepted delay
    clock.advance(seconds=LIST_TTL.total_seconds() - 14 * 60 + 1)
    assert service.allowed(PRIYA).projects == ["PRJ-2401"]
    fake.access["PM-104"] = []
    service.forget(PRIYA)                                       # Simplifier's refresh call
    assert service.allowed(PRIYA).projects == []


# -- Simplifier switched off: saved lists and the 8-hour cap -------------------------------------

def test_with_simplifier_off_the_saved_list_answers_until_it_is_8_hours_old(service, fake, clock):
    fresh = service.allowed(PRIYA)
    assert service.store.latest(PRIYA).projects == ("PRJ-2401", "PRJ-2403")
    fake.switch_off()
    clock.advance(hours=2)
    acc = service.allowed(PRIYA)
    assert acc.source == "saved list" and acc.projects == fresh.projects and acc.fetched_at == START
    assert acc.age(clock()) == dt.timedelta(hours=2)

    clock.advance(hours=5, minutes=59)
    assert service.allowed(PRIYA).age(clock()) <= MAX_AGE           # 7h59m: still answers
    clock.advance(minutes=2)
    acc = service.allowed(PRIYA)
    assert acc.age(clock()) > MAX_AGE                               # 8h01m: the chatbot stops

    fake.switch_on()
    clock.advance(seconds=RETRY_AFTER.total_seconds() + 1)
    acc = service.allowed(PRIYA)
    assert acc.source == "Simplifier" and acc.age(clock()) == dt.timedelta(0)


def test_with_simplifier_off_and_nothing_saved_there_is_no_list(service, fake):
    fake.switch_off()
    acc = service.allowed(DANA)
    assert (acc.projects, acc.problem) == ([], "unavailable")


def test_while_simplifier_is_down_it_is_asked_at_most_once_a_minute(service, fake, clock):
    service.allowed(PRIYA)
    fake.answer = lambda path: (503, {"error": "maintenance"})
    clock.advance(minutes=16)
    assert service.allowed(PRIYA).source == "saved list"
    calls = len(fake.requests)
    for _ in range(5):
        clock.advance(seconds=10)
        service.allowed(PRIYA)
    assert len(fake.requests) == calls
    clock.advance(seconds=RETRY_AFTER.total_seconds())
    service.allowed(PRIYA)
    assert len(fake.requests) > calls


def test_a_broken_answer_falls_back_like_an_outage(service, fake, clock):
    service.allowed(PRIYA)
    fake.answer = lambda path: (200, {"surprise": True})
    clock.advance(minutes=16)
    acc = service.allowed(PRIYA)
    assert acc.source == "saved list" and acc.projects == ["PRJ-2401", "PRJ-2403"]


def test_saved_lists_older_than_the_cap_are_pruned_except_the_newest():
    store = MemorySnapshotStore()
    store.save(Snapshot("a", ("P1",), START))
    store.save(Snapshot("b", ("P2",), START))
    store.save(Snapshot("a", ("P1", "P3"), START + KEEP + dt.timedelta(minutes=1)))
    assert [r.fetched_at for r in store.rows if r.user_id == "a"] == [START + KEEP + dt.timedelta(minutes=1)]
    assert store.latest("b").projects == ("P2",)          # another user's rows are left alone


def test_a_store_that_fails_does_not_stop_a_fresh_answer(fake, clock):
    class Broken(MemorySnapshotStore):
        def save(self, snap):
            raise OSError("database down")
    c = client_for(fake)
    acc = AccessService(c, EndpointResolver(c), Broken(), clock=clock).allowed(PRIYA)
    assert acc.projects == ["PRJ-2401", "PRJ-2403"]


# -- opening a cited PDF ------------------------------------------------------------------------

def test_a_pdf_opens_only_when_simplifier_confirms(service, fake):
    assert service.can_open(PRIYA, "PRJ-2401").ok
    assert service.can_open(PRIYA, "PRJ-2402").reason == "not_assigned"
    assert service.can_open(HELENA, "PRJ-2405").ok
    assert service.can_open("stranger@summitpeak.example", "PRJ-2401").reason == "unmapped"


def test_a_pdf_does_not_open_when_the_project_check_disagrees(fake, clock):
    real = fake.answer

    def answer(path):
        if path.startswith("/user-have-access-to-project/PRJ-2403"):
            return 200, ["PX-201"]                      # Priya was just taken off PRJ-2403
        return real(path)
    fake.answer = answer
    c = client_for(fake)
    svc = AccessService(c, EndpointResolver(c), MemorySnapshotStore(), clock=clock)
    assert svc.can_open(PRIYA, "PRJ-2401").ok
    assert svc.can_open(PRIYA, "PRJ-2403").reason == "not_confirmed"


def test_a_pdf_does_not_open_while_simplifier_is_off(service, fake, clock):
    service.allowed(PRIYA)
    fake.switch_off()
    service.forget()
    assert service.can_open(PRIYA, "PRJ-2401").reason == "unavailable"


def test_the_fake_projects_endpoint_lists_every_sample_project(fake):
    c = client_for(fake)
    payload = c._get("projects")
    assert sorted(p["projectId"] for p in payload) == sorted(PROJECTS)
    assert json.dumps(payload)
