"""Settings → Groups: the groups of Sauron, what uses them, and which company groups lead to them."""
import re

import pytest
import pytest_asyncio

from src.config import settings
from src.datasets import groups as known
from src.sso import store as sso
from tests.test_admin.test_dataset_page import words
from tests.test_admin.test_sign_in import panel  # noqa: F401
from tests.test_admin.test_sso_page import switched_on
from tests.test_admin.test_sso_wizard import desk  # noqa: F401
from tests.test_sso.conftest import ready, store  # noqa: F401

pytestmark = pytest.mark.asyncio
PAGE, API = "/admin/settings/groups", "/admin/api/groups"


@pytest_asyncio.fixture
async def office(desk):  # noqa: F811
    """An administrator and the groups network, field and security, which nothing uses."""
    async def look(query=""):
        reply = await desk.client.get(PAGE + query)
        assert reply.status_code == 200
        return reply.text

    async def do(path="", status=303, **data):
        reply = await desk.client.post(API + path, data=data)
        assert reply.status_code == status, (path, reply.status_code, words(reply.text)[-300:])
        return reply.text

    async def row(name, query=""):
        page = await look(query)
        return next((r for r in re.findall(r'<tr id="group-\d+".*?</tr>', page, re.S) if f"<code>{name}</code>" in r), "")

    async def number(name):
        return (await desk.store.get_acl_group(name)).id

    async def names():
        return [g.name for g in await desk.store.list_acl_groups(active_only=False)]

    async def said():
        return [e.what for e in await sso.events(desk.store)]
    desk.look, desk.do, desk.row, desk.number, desk.names, desk.said = look, do, row, number, names, said
    return desk


async def add_document(store, name="a", groups=("network",)):  # noqa: F811
    await store.add_document(doc_id=name, filename=f"{name}.pdf", doc_type="pdf", acl_groups=list(groups), chunk_count=1, uploaded_by="dana")


# What each group is for

async def test_what_uses_each_group_and_who_gets_into_it(office):
    service = await switched_on(office)
    await sso.map_group(office.store, (await office.group("/network")).id, gives=["network"])
    await office.store.add_dataset("Network guides", "network-guides", default_acl_groups=["network"])
    await add_document(office.store, "a")
    await add_document(office.store, "b", ["network", "field"])
    network = re.findall(r"<td.*?</td>", await office.row("network"), re.S)
    assert "/network" in words(network[1]) and [words(cell) for cell in network[2:4]] == ["1", "2"]
    field = re.findall(r"<td.*?</td>", await office.row("field"), re.S)
    assert words(field[1]) == "None yet" and [words(cell) for cell in field[2:4]] == ["0", "1"]
    # Company groups of a service that nobody uses at the moment don't let anybody in.
    await sso.change_service(office.store, service.id, state="off")
    assert "not in use" in words(await office.row("network"))


async def test_nobody_gets_in_once_only_company_groups_count(office, monkeypatch):
    await switched_on(office)
    assert "Nobody gets in yet" not in await office.look()
    monkeypatch.setattr(settings, "require_own_sign_in", True)
    assert "Nobody gets in yet" in await office.row("security")


async def test_without_a_sign_in_service_the_page_is_about_open_webui(office):
    text = words(await office.look())
    assert "Open WebUI" in text and "Company groups" not in text and "Waiting" not in text


async def test_no_groups_at_all(office):
    for name in await office.names():
        await office.do(f"/{await office.number(name)}/delete")
    assert "No groups yet" in words(await office.look())


# Company groups that lead nowhere yet

async def test_waiting_groups_can_be_mapped_here(office):
    await switched_on(office)
    await office.store.add_acl_group("wiki")
    wiki = await office.group("/wiki")
    waiting = (await office.look()).split('id="waiting"')[1].split("</section>")[0]
    assert "/wiki" in waiting and "/network" in waiting and "/admins" not in waiting and "Keycloak" in waiting and "<time" in waiting
    assert re.search(r'value="wiki">Use “wiki”', waiting)
    await office.do(f"/waiting/{wiki.id}", add="wiki")
    assert (await office.group("/wiki")).gives == ["wiki"] and "/wiki" in await office.row("wiki")
    assert "“/wiki” at Keycloak now gives wiki" in await office.said()
    problem = await office.do(f"/waiting/{(await office.group('/network')).id}", status=422, add="ALL")
    assert "ALL stands for everyone" in words(problem)
    await office.do("/waiting/999", status=404, add="network")


async def test_a_missing_group_can_be_made_from_a_waiting_one(office):
    await switched_on(office)
    await office.do(f"/waiting/{(await office.group('/wiki')).id}", add="new:wiki")
    assert "wiki" in await office.names() and (await office.group("/wiki")).gives == ["wiki"]


async def test_ignoring_and_taking_back(office):
    await switched_on(office)
    wiki = await office.group("/wiki")
    await office.do(f"/waiting/{wiki.id}", ignore="1")
    page = await office.look()
    assert (await office.group("/wiki")).ignored and f'id="waiting-{wiki.id}"' not in page and "Ignored" in page and f'id="ignored-{wiki.id}"' in page
    await office.do(f"/waiting/{wiki.id}", ignore="")
    assert f'id="waiting-{wiki.id}"' in await office.look()


async def test_ignoring_all_spares_those_that_came_later(office):
    service = await switched_on(office)
    for number in range(20):
        await sso.add_company_group(office.store, service.id, f"/other-{number}")
    page = await office.look()
    assert 'data-filter="waiting-rows"' in page
    last = re.search(r'name="last" value="(\d+)"', page)[1]
    later = await sso.add_company_group(office.store, service.id, "/planning")
    await office.do("/waiting", last=last)
    assert [g.id for g in await sso.company_groups(office.store) if g.waiting] == [later.id]
    assert (await office.group("/admins")).panel and not (await office.group("/admins")).ignored
    assert "Ignored (22)" in words(await office.look())  # the 20, /wiki and /network


async def test_a_company_group_that_is_only_an_id_can_get_a_name(office):
    service = await switched_on(office)
    group = await sso.add_company_group(office.store, service.id, "3f2a91c4-0000-4000-8000-1b7e55d0a001")
    assert "Name for this group" in await office.look()
    await office.do(f"/waiting/{group.id}", label="Planning team")
    assert (await sso.company_group(office.store, group.id)).label == "Planning team" and "Create “Planning team”" in await office.look()


# Changing the list

async def test_add_a_group(office):
    await office.do(name=" planning ", display_name="Planning", description="Who plans")
    group = await office.store.get_acl_group("planning")
    assert (group.display_name, group.description, group.active) == ("Planning", "Who plans", True) and "Created the group planning" in await office.said()


@pytest.mark.parametrize("name, why", [("", "needs a name"), ("ALL", "stands for everyone"), ("all", "stands for everyone"), ("a, b", "comma"), ("network", "already is a group")])
async def test_names_that_cannot_be_used(office, name, why):
    before = await office.names()
    page = await office.do(status=422, name=name, description="typed")
    assert why in words(page) and 'value="typed"' in page and await office.names() == before


async def test_change_a_group_whose_name_has_a_slash(office):
    await office.do(name="/sites/north")
    number = await office.number("/sites/north")
    assert 'name="description"' in await office.row("/sites/north", f"?edit={number}")
    await office.do(f"/{number}", display_name="North", description="Sites in the north")
    group = await office.store.get_acl_group("/sites/north")
    assert (group.display_name, group.description) == ("North", "Sites in the north")
    await office.do(f"/{number}/active", active="false")
    assert not (await office.store.get_acl_group("/sites/north")).active and "Off" in words(await office.row("/sites/north"))
    await office.do(f"/{number}/active", active="true")
    assert (await office.store.get_acl_group("/sites/north")).active
    assert "Turned off the group /sites/north" in await office.said()
    await office.do("/999", status=404, display_name="x")


async def use_dataset(office):
    await office.store.add_dataset("Network guides", "network-guides", default_acl_groups=["network"])


async def use_managing(office):
    from sqlalchemy import update

    from src.db.models import Dataset
    await office.store.add_dataset("Network guides", "network-guides")
    async with office.store.session_factory() as db:
        await db.execute(update(Dataset).values(managing_groups=["network"]))
        await db.commit()


async def use_table(office):
    from src.db.models import RegisteredSchema
    async with office.store.session_factory() as db:
        db.add(RegisteredSchema(database="tables", table_name="t1", acl_groups=["network"]))
        await db.commit()


async def use_company_group(office):
    service = await switched_on(office)
    await sso.map_group(office.store, (await office.group("/network")).id, gives=["network"])
    await sso.change_service(office.store, service.id, state="off")


@pytest.mark.parametrize("use, named", [
    (lambda o: add_document(o.store), "1 document"),
    (use_table, "1 table"),
    (use_dataset, "the dataset Network guides"),
    (use_managing, "the dataset Network guides"),
    (lambda o: o.store.add_category("routers", "", ["network"], []), "the category routers"),
    (lambda o: o.store.add_web_connector(name="Wiki", base_url="https://wiki.example.org", acl_groups=["network"], active=False), "the connector Wiki"),
    (lambda o: o.store.open_upload(job_id="1", action="add", filename="b.pdf", acl_groups=["network"]), "1 upload"),
    (lambda o: o.store.add_persona("dana", "Dana", groups=["network"]), "the test person Dana"),
    (use_company_group, "the company group /network"),
])
async def test_only_what_nothing_uses_can_be_deleted(office, use, named):
    """The page may be old, so what uses a group is looked up again when somebody deletes it."""
    number = await office.number("network")
    assert "Delete" in await office.row("network", f"?edit={number}")
    await use(office)
    shown = await office.row("network", f"?edit={number}")
    assert named in words(shown) and f"/{number}/delete" not in shown
    assert named in words(await office.do(f"/{number}/delete", status=409))
    assert "network" in await office.names()


async def test_delete_a_group(office):
    await office.do(f"/{await office.number('field')}/delete")
    assert "field" not in await office.names() and "Deleted the group field" in await office.said()


async def test_names_in_use_that_are_not_in_the_list(office):
    await add_document(office.store, "a", ["old-team", "ALL"])
    await office.store.add_dataset("Guides", "guides", default_acl_groups=["night-shift"])
    note = (await office.look()).split('id="unlisted"')[1].split("</div>")[0]
    assert "old-team" in note and "night-shift" in note and "ALL" not in note
    await office.do("/unlisted")
    assert {"old-team", "night-shift"} <= set(await office.names()) and "ALL" not in await office.names()
    assert 'id="unlisted"' not in await office.look()


# What Sauron once came with

@pytest_asyncio.fixture
async def older(office):
    """An installation from the time when Sauron came with groups, test persons and groups for its categories."""
    for group in known.EXAMPLE_GROUPS:
        await office.store.add_acl_group(**group)
    for person in known.EXAMPLE_PEOPLE:
        await office.store.add_persona(**person)
    await office.store.add_category("it_sops", "", ["it_support", "devops"], [])
    await office.store.add_category("contracts", "", ["contracts", "network"], [])  # somebody changed this one
    return office


async def test_examples_are_shown_before_they_are_removed(older):
    await add_document(older.store, "a", ["finance"])
    await older.store.update_acl_group("medical", description="Our nurses")
    await older.store.update_persona("alice", groups=[*known.EXAMPLE_PEOPLE[4]["groups"], "network"])
    part = (await older.look()).split('id="examples"')[1].split("</section>")[0]
    shown = set(re.findall(r'name="group" value="([^"]+)"', part))
    # finance has a document, medical was changed, contracts is given by a category that somebody changed.
    assert shown == {g["name"] for g in known.EXAMPLE_GROUPS} - {"finance", "medical", "contracts"}
    assert "Bob" in part and "Dave" in part and "it_sops" in part and "Alice" in part
    await older.do("/examples", group=sorted(shown))
    assert set(await older.names()) == {"network", "field", "security", "finance", "medical", "contracts"}
    people = {p.name: p.groups for p in await older.store.list_personas(active_only=False)}
    assert people == {"mike": ["finance"], "carol": ["contracts"], "alice": ["finance", "contracts", "medical", "network"]}
    assert (await older.store.get_category("it_sops")).acl_groups == [] and (await older.store.get_category("contracts")).acl_groups == ["contracts", "network"]
    assert 'id="examples"' not in await older.look()
    assert any(what.startswith("Removed the example groups") and "it_support" in what for what in await older.said())


async def test_an_example_that_is_used_by_now_stays(older):
    await add_document(older.store, "a", ["devops"])
    await older.do("/examples", group=["devops", "it_support", "network"])
    names = await older.names()
    assert "devops" in names and "network" in names and "it_support" not in names and "clinical" in names


async def test_there_is_nothing_about_examples_without_any(office):
    assert "xample" not in words(await office.look()).replace("example.org", "")


# Around it

async def test_the_other_pages_lead_here(office):
    security = await office.client.get("/admin/settings/security")
    assert f'href="{PAGE}"' in security.text and "Playground Personas" in security.text and "ACL Groups" not in security.text


async def test_without_test_persons_the_playground_works(office):
    await add_document(office.store)
    page = (await office.client.get("/admin/playground")).text
    assert "Someone who may see everything" in page and "Other groups" in page and "No persona has" not in page
    security = (await office.client.get("/admin/settings/security")).text
    assert "No test person has" not in security
    await office.store.add_persona("dana", "Dana", groups=["field"])
    assert "No persona has" in (await office.client.get("/admin/playground")).text
    security = (await office.client.get("/admin/settings/security")).text
    assert "No test person has" in security and "Alice" not in security


async def test_only_administrators(office):
    office.client.cookies.clear()
    assert (await office.client.get(PAGE)).status_code in (302, 303, 307)
    assert (await office.client.post(API, data={"name": "x"})).status_code == 401 and "x" not in await office.names()
