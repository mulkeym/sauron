"""The tables of single sign-on."""
import time

import pytest
from sqlalchemy import inspect, text

from src.db.metadata import MetadataStore
from src.sso import store as sso
from src.sso.oidc import Connection

ONE = Connection("https://login.example.org", "sauron", "made-up-secret", field="groups", programs=("open-webui",))


@pytest.mark.asyncio
async def test_a_service_and_its_draft(store):
    made = await sso.add_service(store, "Keycloak", draft=ONE)
    assert (made.name, made.state, made.connection, made.draft) == ("Keycloak", "new", None, ONE)
    changed = await sso.change_service(store, made.id, state="on", connection=ONE, draft=None, name="Company")
    assert (changed.name, changed.state, changed.connection, changed.draft) == ("Company", "on", ONE, None)
    assert await sso.service(store, made.id) == changed
    assert [s.id for s in await sso.services(store, "on")] == [made.id] and await sso.services(store, "off") == []
    assert await sso.service(store, 99) is None and await sso.change_service(store, 99, name="x") is None
    assert "made-up-secret" not in repr(changed)


@pytest.mark.asyncio
async def test_seen_groups_wait_and_nobody_is_noted(store):
    one = await sso.add_service(store, "Keycloak", draft=ONE)
    two = await sso.add_service(store, "Other", draft=ONE)
    await sso.remember(store, one.id, ["/network", "/wiki", "/network"])
    await sso.remember(store, one.id, ["/wiki", "/field"])
    await sso.remember(store, two.id, ["/network"])
    await sso.remember(store, one.id, [])
    found = await sso.company_groups(store, one.id)
    assert [(g.value, g.gives, g.panel, g.waiting) for g in found] == [("/field", [], False, True), ("/network", [], False, True), ("/wiki", [], False, True)]
    assert len(await sso.company_groups(store)) == 4
    async with store.engine.begin() as db:
        columns = await db.run_sync(lambda c: {x["name"] for x in inspect(c).get_columns("company_groups")})
    assert columns == {"id", "service_id", "value", "label", "gives", "panel", "ignored", "first_seen"}


@pytest.mark.asyncio
async def test_mapping_a_group(store):
    service = await sso.add_service(store, "Keycloak", draft=ONE)
    await sso.remember(store, service.id, ["/network"])
    group = (await sso.company_groups(store, service.id))[0]
    changed = await sso.map_group(store, group.id, gives=["network", "field", "network"], label=" Network team ")
    assert (changed.gives, changed.label, changed.shown, changed.waiting) == (["network", "field"], "Network team", "Network team", False)
    assert (await sso.map_group(store, group.id, panel=True)).gives == ["network", "field"]
    await sso.remember(store, service.id, ["/network"])
    assert (await sso.company_groups(store, service.id))[0].gives == ["network", "field"]
    for wrong in (["ALL"], ["@everyone"], ["nobody-knows-this"]):
        with pytest.raises(sso.Unusable):
            await sso.map_group(store, group.id, gives=wrong)
    assert await sso.map_group(store, 99, gives=[]) is None
    many = [f"/other-{n}" for n in range(1200)]
    assert [g.value for g in await sso.matching(store, service.id, [*many, "/network"])] == ["/network"]
    assert await sso.matching(store, service.id, []) == [] and await sso.matching(store, 99, ["/network"]) == []
    assert not (await sso.map_group(store, group.id, gives=[], panel=False, ignored=True)).waiting


@pytest.mark.asyncio
async def test_a_group_that_is_off_can_stay_but_not_be_chosen(store):
    service = await sso.add_service(store, "Keycloak", draft=ONE)
    group = await sso.add_company_group(store, service.id, "/network")
    await sso.map_group(store, group.id, gives=["network"])
    await store.set_acl_group_active("network", False)
    await store.set_acl_group_active("field", False)
    assert (await sso.map_group(store, group.id, gives=["network", "security"])).gives == ["network", "security"]
    with pytest.raises(sso.Unusable):
        await sso.map_group(store, group.id, gives=["field"])


@pytest.mark.asyncio
async def test_a_typed_group(store):
    service = await sso.add_service(store, "Keycloak", draft=ONE)
    made = await sso.add_company_group(store, service.id, "  /planning ")
    assert made.value == "/planning"
    assert (await sso.add_company_group(store, service.id, "/planning")).id == made.id
    for wrong in ("", "  ", "x" * 1001):
        with pytest.raises(sso.Unusable):
            await sso.add_company_group(store, service.id, wrong)


@pytest.mark.asyncio
async def test_a_begun_sign_in_is_taken_once(store):
    now = int(time.time())
    begun = {"state_hash": "s", "browser_hash": "b", "service_id": 1, "place": "panel", "purpose": "sign-in", "next": "/admin/", "nonce": "n", "verifier": "v",
             "return_to": "https://sauron.example.org/admin/signed-in"}
    await sso.add_begun(store, **begun, expires_at=now + 60)
    await sso.add_begun(store, **{**begun, "state_hash": "old"}, expires_at=now - 1)
    assert (await sso.take_begun(store, "s")).nonce == "n"
    assert await sso.take_begun(store, "s") is None and await sso.take_begun(store, "old") is None


@pytest.mark.asyncio
async def test_removing_a_service_removes_what_belongs_to_it(store):
    now = int(time.time())
    one, two = [await sso.add_service(store, name, draft=ONE) for name in ("One", "Two")]
    for service in (one, two):
        await sso.remember(store, service.id, ["/network"])
        await sso.add_signed_in(store, token_hash=f"t{service.id}", place="panel", name="dana", service_id=service.id, subject="p-1", company_groups=["/network"],
                                expires_at=now + 60)
    await sso.remove_service(store, one.id)
    assert await sso.service(store, one.id) is None and [g.service_id for g in await sso.company_groups(store)] == [two.id]
    assert await sso.signed_in(store, f"t{one.id}") is None and (await sso.signed_in(store, f"t{two.id}")).name == "dana"
    assert await sso.signed_in(store, "unknown") is None


@pytest.mark.asyncio
async def test_events_latest_first(store):
    for number in range(3):
        await sso.record(store, "dana", f"Signed in {number}", "in")
    assert [(e.who, e.what, e.kind) for e in await sso.events(store, limit=2)] == [("dana", "Signed in 2", "in"), ("dana", "Signed in 1", "in")]
    assert await sso.forget_events(store, days=1) == 0
    async with store.engine.begin() as db:
        await db.execute(text("UPDATE access_events SET at = '2020-01-01 00:00:00.000000' WHERE what = 'Signed in 0'"))
    assert await sso.forget_events(store, days=0) == 0
    assert await sso.forget_events(store, days=365) == 1


@pytest.mark.asyncio
async def test_who_asks_with_a_sign_in(store):
    await sso.saw_question(store, "dana", ["open-webui"])
    await sso.saw_question(store, "lee", None)
    await sso.saw_question(store, "sam", None, ["other"], "made for other", service_id=7)
    await sso.saw_question(store, "lee", ["open-webui"])
    people = {p.name: p for p in await sso.question_people(store, days=30)}
    assert people["dana"].with_own and people["lee"].with_own and not people["sam"].with_own
    assert people["sam"].problem == "made for other" and people["sam"].programs == ["other"] and people["sam"].service_id == 7
    await sso.saw_question(store, "dana", None)
    assert not {p.name: p for p in await sso.question_people(store, days=30)}["dana"].with_own


@pytest.mark.asyncio
async def test_an_older_database_gets_the_tables(tmp_path):
    first = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    await first.init()
    async with first.engine.begin() as db:
        for table in ("sign_in_services", "company_groups", "sign_ins_begun", "signed_in", "access_events", "question_people"):
            await db.execute(text(f"DROP TABLE {table}"))
    await first.engine.dispose()
    again = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    await again.init()
    assert await sso.services(again) == [] and await sso.company_groups(again) == [] and await sso.events(again) == []
    await again.engine.dispose()
