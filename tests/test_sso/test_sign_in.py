"""The way to a service and back."""
import time

import pytest

from src.config import settings
from src.sso import sessions, sign_in, store as sso
from src.sso.oidc import Connection, Problem
from src.sso.sessions import DOCUMENTS, PANEL
from tests.test_sso.standin import ADDRESS


@pytest.mark.asyncio
async def test_in_with_rights(ready):
    came = await ready.go(next="/admin/documents?x=1")
    assert (came.kind, came.next) == ("in", "/admin/documents?x=1")
    person = await sessions.person(ready.store, PANEL, came.token)
    assert (person.name, person.groups, person.panel) == ("dana@example.org", ["network"], True)
    assert (await sso.service(ready.store, ready.id)).last_sign_in_at
    assert [(e.who, e.kind) for e in await sso.events(ready.store)] == [("dana@example.org", "in")]
    assert [g.value for g in await sso.company_groups(ready.store) if g.waiting] == ["/wiki"]


@pytest.mark.asyncio
@pytest.mark.parametrize("place, groups", [(PANEL, ["/network"]), (PANEL, []), (DOCUMENTS, ["/admins"]), (DOCUMENTS, ["/wiki", "network"])])
async def test_without_rights_there_is_no_session(ready, place, groups):
    ready.there.person["groups"] = groups
    came = await ready.go(place)
    assert (came.kind, came.token, came.name, came.groups, came.state) == ("nothing", "", "dana@example.org", groups, "ok")
    assert [e.kind for e in await sso.events(ready.store)] == ["refused"]
    async with ready.store.session_factory() as db:
        from sqlalchemy import func, select
        from src.db.models import SignedIn
        assert (await db.execute(select(func.count()).select_from(SignedIn))).scalar() == 0


@pytest.mark.asyncio
async def test_why_no_groups_arrived(ready):
    ready.there.person["groups"] = None
    assert (await ready.go()).state == "missing"
    ready.there.person["hasgroups"] = True
    assert (await ready.go()).state == "too_many"


@pytest.mark.asyncio
async def test_a_way_back_works_once_and_in_one_browser(ready):
    url = await sign_in.start(ready.store, await sso.service(ready.store, ready.id), PANEL, "", "b" * 43)
    back = ready.there.sign_in(url)
    assert (await sign_in.arrive(ready.store, PANEL, back, "c" * 43)).kind == "problem"
    assert (await ready.go()).kind == "in"
    url = await sign_in.start(ready.store, await sso.service(ready.store, ready.id), PANEL, "", "b" * 43)
    back = ready.there.sign_in(url)
    assert (await sign_in.arrive(ready.store, PANEL, back, "b" * 43)).kind == "in"
    again = await sign_in.arrive(ready.store, PANEL, back, "b" * 43)
    assert again.kind == "problem" and "already" in str(again.problem)
    for query in ({}, {"state": "made-up", "code": "x"}, {"code": "x"}):
        assert (await sign_in.arrive(ready.store, PANEL, query, "b" * 43)).kind == "problem"
    assert (await ready.go(PANEL, at=DOCUMENTS)).kind == "problem"
    assert (await ready.go(with_browser="")).kind == "problem"


@pytest.mark.asyncio
async def test_two_tabs_at_once(ready):
    service = await sso.service(ready.store, ready.id)
    one, two = [ready.there.sign_in(await sign_in.start(ready.store, service, PANEL, "", "b" * 43)) for _ in range(2)]
    assert [(await sign_in.arrive(ready.store, PANEL, back, "b" * 43)).kind for back in (two, one)] == ["in", "in"]


@pytest.mark.asyncio
async def test_it_took_too_long(ready, monkeypatch):
    monkeypatch.setattr(sign_in, "MINUTES", 0)
    assert "10 minutes" in str((await ready.go()).problem) or "longer" in str((await ready.go()).problem)


@pytest.mark.asyncio
async def test_what_the_service_says(ready):
    came = await ready.go(back={"error": "access_denied", "error_description": "<b>Not</b> assigned " + "x" * 999})
    assert came.kind == "problem" and "<b>Not</b> assigned" in str(came.problem) and len(str(came.problem)) < 500
    assert "sign in there" in str((await ready.go(back={"error": "login_required"})).problem).lower()
    assert (await ready.go(back={"iss": "https://other.example.org"})).kind == "problem"
    assert (await ready.go(back={"code": ""})).kind == "problem"
    ready.there.id_token = {"nonce": "other"}
    assert (await ready.go()).kind == "problem"


@pytest.mark.asyncio
async def test_a_service_that_is_off_or_gone(ready):
    service = await sso.service(ready.store, ready.id)
    back = ready.there.sign_in(await sign_in.start(ready.store, service, PANEL, "", "b" * 43))
    await sso.change_service(ready.store, ready.id, state="off")
    came = await sign_in.arrive(ready.store, PANEL, back, "b" * 43)
    assert came.kind == "problem" and "switched off" in str(came.problem)
    with pytest.raises(Problem):
        await sign_in.start(ready.store, await sso.service(ready.store, ready.id), PANEL, "", "b" * 43)


@pytest.mark.asyncio
async def test_a_service_that_doesnt_answer(ready):
    ready.there.down = True
    with pytest.raises(Problem, match="can't be reached"):
        await ready.go()


@pytest.mark.asyncio
async def test_nobody_is_sent_to_a_service_that_went_down(ready, monkeypatch):
    """Its description is remembered. But the browser would only show an error there, without the emergency account."""
    assert (await ready.go()).kind == "in"
    ready.there.down = True
    monkeypatch.setattr("src.sso.oidc.time.monotonic", lambda now=time.monotonic(): now + 61)
    with pytest.raises(Problem, match="can't be reached"):
        await ready.go()


@pytest.mark.parametrize("place, text, expected", [
    (PANEL, "/admin/documents", "/admin/documents"), (PANEL, "/admin/questions?days=7&place=a%20b", "/admin/questions?days=7&place=a%20b"), (PANEL, "/admin", "/admin/"),
    *((PANEL, bad, "/admin/") for bad in (
        "", "//evil.example.org", "/\\evil.example.org", "https://evil.example.org/admin/", "/admin/../../x", "/admin/%2e%2e/x", "/admin/a\r\nSet-Cookie: x", "/administrator",
        "/admin/login", "/admin/logout", "/admin/emergency", "/admin/sign-in/1", "/admin/signed-in?code=1", "/admin/api/overview/now", "/admin//evil.example.org",
        "/admin/x" + "y" * 3000)),
    (DOCUMENTS, "/my-documents/x", ""),
])
def test_where_somebody_may_be_sent_afterwards(place, text, expected):
    assert sign_in.safe_next(place, text) == expected


@pytest.mark.asyncio
async def test_the_addresses_come_from_the_settings(ready, monkeypatch):
    assert sign_in.return_address(PANEL) == "https://sauron.example.org/admin/signed-in"
    assert sign_in.return_address(DOCUMENTS) == "https://chat.example.org/sauron/my-documents/signed-in"
    monkeypatch.setattr(settings, "control_panel_address", "")
    with pytest.raises(Problem, match="address of the control panel"):
        await ready.go()


@pytest.mark.asyncio
async def test_a_try_changes_nothing(ready):
    await sso.change_service(ready.store, ready.id, draft=Connection(ADDRESS, "sauron", "made-up-secret"))
    before = await sso.service(ready.store, ready.id)
    came = await ready.go(purpose="try")
    assert (came.kind, came.token) == ("tried", "")
    tried = sign_in.tried(ready.id)
    assert (tried.name, tried.fields["groups"]) == ("dana@example.org", ["/network", "/admins", "/wiki"])
    assert await sso.service(ready.store, ready.id) == before and await sso.events(ready.store) == []
    assert not [g for g in await sso.company_groups(ready.store) if g.waiting]
    # Something else than what was tried has to be tried again.
    await sso.change_service(ready.store, ready.id, draft=Connection(ADDRESS, "another", "made-up-secret"))
    assert not sign_in.same(tried.connection, (await sso.service(ready.store, ready.id)).draft)
    assert sign_in.tried(99) is None


@pytest.mark.asyncio
async def test_a_draft_isnt_used_for_a_real_sign_in(ready):
    await sso.change_service(ready.store, ready.id, draft=Connection("https://nowhere.example.org", "x"))
    assert (await ready.go()).kind == "in"
