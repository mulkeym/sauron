"""A dataset that is open to everyone: what opens with it, what never does, and what the pages say about it."""
import html as markup
import re

import pytest
from fastapi import HTTPException

from src.admin import routes
from src.datasets import service
from src.datasets.everyone import OPEN, with_open, without_open
from src.datasets.groups import usage
from src.sso import store as sso
from src.widgets import store as widgets
from tests.test_admin.test_dataset_access import library  # noqa: F401
from tests.test_admin.test_dataset_page import page  # noqa: F401

pytestmark = pytest.mark.asyncio


def words(page):  # noqa: F811
    return " ".join(markup.unescape(re.sub(r"<[^>]+>", " ", page)).split()).replace(" ,", ",").replace(" .", ".")


async def record(library, doc_id, groups, inherited, dataset_id=None):  # noqa: F811
    """What the last step of loading a file does."""
    return await service.record_document(library.store, library.vectors, library.registry, doc_id=doc_id, dataset_id=library.dataset.id if dataset_id is None else dataset_id, acl_groups=groups,
                                         inherited=inherited, filename=doc_id + ".pdf", doc_type="pdf", chunk_count=1, uploaded_by="tester")


# What opens, and what stays closed

async def test_opening_reaches_every_place_and_closing_takes_it_away(library):  # noqa: F811
    plan = await library.save(["ops"], open_to_all=True)
    assert await library.groups_of("a-1") == await library.groups_of("a-2") == sorted([OPEN, "ops"])
    assert service.effects(plan) == ["Everyone gains access to 2 documents and 2 tables."]
    assert library.finds(OPEN) == {"a-1", "a-2"} and await library.groups_of("b-1") == ["legal"]
    await library.save(["ops"])
    assert library.finds(OPEN) == {"a-1", "a-2"}, "Another change leaves it open"
    plan = await library.save(["ops"], open_to_all=False)
    assert service.effects(plan) == ["Everyone else loses access to 2 documents and 2 tables."]
    assert library.finds(OPEN) == set() and await library.groups_of("a-1") == ["ops"]


async def test_a_saved_answer_ends_with_the_opening(library):  # noqa: F811
    """Also if the widget has another open dataset, so that it goes on."""
    from src.retrieval.query_scope import resolve_query_scope
    await library.save(["ops"], open_to_all=True)
    await service.save_dataset(library.store, library.vectors, library.registry, library.other.id, name=library.other.name, description="", groups=["lab"], active=True, open_to_all=True)

    async def scope():
        return await resolve_query_scope([OPEN], library.store, dataset_ids=[library.dataset.id, library.other.id])
    before = await scope()
    assert {"a-1", "a-2"} <= set(before.doc_ids) and (await scope()).revision == before.revision
    await library.save(["ops"], open_to_all=False)
    after = await scope()
    assert after.revision != before.revision and not {"a-1", "a-2"} & set(after.doc_ids)


async def test_a_file_with_its_own_groups_opens_only_if_asked(library):  # noqa: F811
    await library.save(["ops"], open_to_all=True)
    assert library.finds(OPEN) == {"a-1", "a-2"}
    await library.save(["ops"], include_own=True)
    assert library.finds(OPEN) == {"a-1", "a-2", "b-1"}


async def test_own_groups_are_never_everyone(library):  # noqa: F811
    await library.save(["ops"], open_to_all=True)
    here = (library.store, library.vectors, library.registry)
    await service.set_document(*here, "a-1", groups=["ops", OPEN], own=True)
    assert await library.groups_of("a-1") == ["ops"]
    await service.set_document(*here, "a-1", groups=None)
    assert OPEN in await library.groups_of("a-1"), "It follows its dataset again"
    await service.set_document(*here, "a-1", groups=["ops"], category="x")
    doc = await library.store.get_document("a-1")
    assert OPEN in doc.acl_groups and not doc.own_groups, "The list of documents shows only the groups. Saving them as they were changes nothing"
    await service.set_document(*here, "a-1", groups=["legal", OPEN])
    assert await library.groups_of("a-1") == ["legal"]


@pytest.mark.parametrize("to_lab, keep", [(True, True), (False, False), (False, True)])
async def test_a_file_that_leaves_is_no_longer_open(library, to_lab, keep):  # noqa: F811
    await library.save(["ops"], open_to_all=True)
    here = (library.store, library.vectors, library.registry)
    target = library.other.id if to_lab else 0
    plan, *_ = await service.plan_move(library.store, "a-1", target, keep)
    assert service.effects(plan) == ["Everyone else loses access to 1 document and 2 tables."]
    await service.move_document(*here, "a-1", target, keep)
    assert await library.groups_of("a-1") == ["ops"]


async def test_a_file_that_comes_in_is_open_unless_it_keeps_its_groups(library):  # noqa: F811
    await library.save(["ops"], open_to_all=True)
    here = (library.store, library.vectors, library.registry)
    await service.move_document(*here, "elsewhere", library.dataset.id, True)
    assert library.finds(OPEN) == {"a-1", "a-2"}
    await service.move_document(*here, "elsewhere", library.dataset.id, False)
    assert library.finds(OPEN) == {"a-1", "a-2", "elsewhere"}


async def test_a_file_that_is_loading_gets_what_its_dataset_has_at_the_end(library):  # noqa: F811
    began = ["ops", OPEN]
    assert (await record(library, "closed-since", began, began)).acl_groups == ["ops"]
    assert (await record(library, "dataset-gone", began, began, dataset_id=0)).acl_groups == ["ops"]
    assert (await record(library, "typed", began, None)).acl_groups == ["ops"]
    await library.save(["ops"], open_to_all=True)
    assert OPEN in (await record(library, "opened-since", ["ops"], ["ops"])).acl_groups
    assert (await record(library, "own", ["ops"], None)).acl_groups == ["ops"]


async def test_a_dataset_can_be_open_without_any_group(library):  # noqa: F811
    await library.save([], open_to_all=True)
    assert await library.groups_of("a-1") == [OPEN] and library.finds("ops") == {"elsewhere"}


async def test_a_category_never_opens_anything(library):  # noqa: F811
    """A new category gets the groups of the file it was found with. Other files then get those of the category."""
    assert (await library.store.add_category("found", "", ["ops", OPEN], [])).acl_groups == ["ops"]


async def test_everybody_has_it_only_while_something_is_open(library):  # noqa: F811
    assert await with_open(library.store, ["lab", OPEN]) == ["lab"]
    await library.save(["ops"], open_to_all=True)
    assert await with_open(library.store, ["lab", OPEN]) == await with_open(library.store, ["lab"]) == ["lab", OPEN]
    await library.save(["ops"], active=False)
    assert await with_open(library.store, ["lab"]) == ["lab"] and without_open(["lab", OPEN]) == ["lab"]


async def test_it_is_not_in_the_lists_of_groups(library):  # noqa: F811
    await library.save(["ops"], open_to_all=True)
    assert OPEN not in await usage(library.store)
    assert OPEN not in await library.store.uncovered_document_groups()


# Nobody can give it by hand

TYPED = [("/admin/api/datasets/{d}", {"name": "WAN", "active": "on", "groups": ["ops", OPEN]}), ("/admin/api/datasets/{d}", {"name": "WAN", "active": "on", "groups": ["ops"], "managing": ["@Everyone"]}),
         ("/admin/api/documents/a-1/access", {"mode": "own", "groups": [OPEN]}), ("/admin/api/categories/add", {"name": "c", "acl_groups": f"ops, {OPEN}"}),
         ("/admin/api/categories/x/update", {"acl_groups": OPEN}), ("/admin/api/connectors/create", {"name": "c", "base_url": "https://example.org", "acl_groups": OPEN}),
         ("/admin/api/personas/add", {"name": "p", "extra_groups": OPEN}), ("/admin/api/personas/x/update", {"groups": [OPEN]}), ("/admin/api/groups", {"name": OPEN})]


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("path, form", TYPED, ids=[f"{p.split('/')[3]}-{i}" for i, (p, _) in enumerate(TYPED)])
async def test_it_cannot_be_typed(page, path, form, opened):  # noqa: F811
    if opened:
        await page.save(["ops"], open_to_all=True)
    reply = await page.client.post(path.format(d=page.dataset.id), data=form)
    assert reply.status_code == 422 and "open" in words(reply.text).lower(), (reply.status_code, reply.text[:300])
    assert (OPEN in await page.groups_of("a-1")) is opened


async def test_it_cannot_be_typed_for_a_file(page):  # noqa: F811
    from unittest.mock import AsyncMock, patch
    reply = await page.client.put("/admin/api/documents/a-1", data={"acl_groups": f"ops, {OPEN}"})
    assert reply.status_code == 422 and await page.groups_of("a-1") == ["ops"]
    with patch.object(routes, "ingest_queue", AsyncMock()) as queue:
        reply = await page.client.post("/admin/api/documents/upload", data={"acl_groups": OPEN, "dataset_id": page.dataset.id}, files={"files": ("x.txt", b"x")})
        assert reply.status_code == 422 and not queue.submit.called


# The page of a dataset

async def test_the_page_opens_and_closes_it(page):  # noqa: F811
    text = words((await page.client.get(page.url)).text)
    assert "Without sign-in" in text and "Open to everyone" in text and "No widget without sign-in can search this dataset." in text
    form = {"name": "WAN", "active": "on", "groups": ["ops"], "managing": ["owners"]}
    preview = words((await page.client.post(page.api + "/preview", data={**form, "open": "on"})).text)
    assert "2 of 3 files can be read by anyone who reaches a widget" in preview and "1 file has groups of its own and stays closed." in preview
    assert "Files that are added later are open too" in preview and "Everyone gains access to 2 documents and 2 tables." in preview
    assert "Everyone in owners can add, replace and delete these documents." in preview, "Everybody can read it, so they need no other group"
    assert OPEN not in preview and await page.groups_of("a-1") == ["ops"]
    assert (await page.client.post(page.api, data={**form, "open": "on"})).status_code == 200
    assert OPEN in await page.groups_of("a-1")
    html = (await page.client.get(page.url)).text
    assert re.search(r'name="open" value="on" checked', html) and OPEN not in html and "isn't in Sauron's list of groups" not in words(html).replace("ops isn't", "").replace("owners isn't", "")
    assert "Everyone can use them as soon as they are read" in words(html)
    listed = (await page.client.get("/admin/datasets")).text
    assert "WAN On ops, everyone owners 3" in words(listed) and OPEN not in listed
    assert (await page.client.post(page.api, data=form)).status_code == 200
    assert await page.groups_of("a-1") == ["ops"]
    assert [(e.who, e.what) for e in await sso.events(page.store)] == [("admin", 'Closed the dataset "WAN" to people without its groups'), ("admin", 'Opened the dataset "WAN" to everyone')]


async def test_an_open_dataset_without_groups_is_ready_to_use(page):  # noqa: F811
    await page.save([], open_to_all=True)
    text = words((await page.client.get(page.url)).text)
    assert "Choose who can use this dataset" not in text and "Nobody will be able to use" not in text and "until you choose" not in text and "a-1.pdf Same as dataset" in text


async def test_the_page_names_the_widgets_without_sign_in(page, monkeypatch):  # noqa: F811
    monkeypatch.setattr("src.config.settings.widgets_address", "https://chat.example.org")
    await page.save(["ops"], open_to_all=True)
    made = {**widgets.BLANK, "datasets": [page.dataset.id], "sites": "https://www.example.org", "networks": "10.0.0.0/8"}
    public = await widgets.save(page.store, "ana", None, {**made, "name": "Public questions", "who": "anyone"})
    await widgets.save(page.store, "ana", None, {**made, "name": "For staff", "who": "signed"})
    html = (await page.client.get(page.url)).text
    assert "Used by the widget Public questions, which is off." in words(html) and f'href="/admin/widgets/{public.id}"' in html and "For staff" not in html
    await widgets.switch(page.store, "ana", public.id, True)
    assert "Used by the widget Public questions, which is on." in words((await page.client.get(page.url)).text)
    closing = words((await page.client.post(page.api + "/preview", data={"name": "WAN", "active": "on", "groups": ["ops"]})).text)
    assert "The widget Public questions can no longer search it." in closing


async def test_other_pages_say_it_in_words(page):  # noqa: F811
    await page.save(["ops"], open_to_all=True)
    for path in ("/admin/documents", "/admin/api/documents/a-1/access", "/admin/api/documents/a-1/move", "/admin/api/documents/a-1/edit", "/admin/api/documents/a-1/row"):
        reply = await page.client.get(path)
        assert reply.status_code == 200 and OPEN not in reply.text, path
    assert "ops, everyone" in words((await page.client.get("/admin/api/documents/a-1/row")).text)
    assert "Same as the dataset (ops, everyone)" in words((await page.client.get("/admin/api/documents/a-1/access")).text)
    moved = words((await page.client.post("/admin/api/documents/a-1/move/preview", data={"dataset_id": 0})).text)
    assert "Everyone else loses access to 1 document and 2 tables." in moved


async def test_the_programming_interface_refuses_it(library):  # noqa: F811
    from src.api import routes_ingest
    from src.auth.models import UserContext
    import json
    from unittest.mock import patch
    with patch.object(routes_ingest, "get_metadata_store", lambda: library.store):
        admin = UserContext(username="a", groups=["ALL", OPEN])
        for dataset_id in (0, library.dataset.id):
            with pytest.raises(HTTPException) as refused:
                await routes_ingest._resolve_ingest_groups(json.dumps(["ops", OPEN]), dataset_id, admin)
            assert refused.value.status_code == 422
        groups, inherited = await routes_ingest._resolve_ingest_groups("[]", 0, UserContext(username="a", groups=["ALL", "ops", OPEN]))
        assert OPEN not in groups and inherited is None, "A file without a dataset gets the groups of its uploader"
        await library.save(["ops"], open_to_all=True)
        assert await routes_ingest._resolve_ingest_groups(json.dumps(["ops", OPEN]), library.dataset.id, admin) == (["ops", OPEN], ["ops", OPEN]), "Exactly those of the dataset"
