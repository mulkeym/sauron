"""Who may change the files of a dataset: people in one of its managing groups and in one that can read it."""
import re

import pytest
from sqlalchemy import text

from src.datasets import access
from src.datasets.service import DatasetError, Outdated, version
from src.db.metadata import MetadataStore
from tests.test_admin.test_dataset_access import library  # noqa: F401
from tests.test_admin.test_dataset_page import FORM, page, words  # noqa: F401

pytestmark = pytest.mark.asyncio


async def dataset(library, reading=("network", "field"), managing=("network-owners",), active=True):  # noqa: F811
    await library.save(list(reading), managing=list(managing), active=active)
    return await library.store.get_dataset(library.dataset.id)


@pytest.mark.parametrize("groups, reads, manages", [
    (["network", "network-owners"], True, True),
    (["field", "network-owners", "sales"], True, True),
    (["network-owners"], False, False),
    (["network"], True, False),
    (["sales"], False, False),
    ([], False, False),
    (["Network", "network-owners"], False, False),  # names count exactly as they are written
    (["ALL"], True, True),
])
async def test_managing_takes_a_managing_and_a_reading_group(library, groups, reads, manages):  # noqa: F811
    shared = await dataset(library)
    assert (access.reads(shared, groups), access.manages(shared, groups)) == (reads, manages)


async def test_one_group_can_be_both(library):  # noqa: F811
    assert access.manages(await dataset(library, managing=["field"]), ["field"])


@pytest.mark.parametrize("change", [dict(active=False), dict(reading=()), dict(managing=())])
async def test_some_datasets_are_left_to_the_administrator(library, change):  # noqa: F811
    assert not access.manages(await dataset(library, **change), ["network", "network-owners"])


async def test_a_dataset_that_is_off_is_not_even_managed_with_all_groups(library):  # noqa: F811
    """Its documents are hidden from everyone but the administrator, so there is nothing to manage."""
    assert not access.manages(await dataset(library, active=False), ["ALL"])


async def test_nobody_manages_a_new_dataset(library):  # noqa: F811
    assert library.other.managing_groups == []
    assert not access.manages(library.other, ["lab"])


async def test_someone_who_cannot_read_learns_only_that_a_group_is_missing(library):  # noqa: F811
    await dataset(library)

    async def found(*groups):
        result = await access.managed(library.store, list(groups))
        return [d.name for d in result.datasets], result.reader_missing
    assert await found("network", "network-owners") == (["WAN"], False)
    assert await found("network-owners") == ([], True)
    assert await found("network") == ([], False)
    await dataset(library, active=False)
    assert await found("network-owners") == ([], False)


async def test_a_document_with_its_own_groups_is_for_those_only(library):  # noqa: F811
    doc = await library.store.get_document("b-1")
    assert access.sees(doc, ["legal"]) and access.sees(doc, ["ALL"]) and not access.sees(doc, ["ops"])


async def test_an_older_database_starts_without_managers(tmp_path):
    address = f"sqlite+aiosqlite:///{tmp_path}/old.db"
    store = MetadataStore(address)
    await store.init()
    await store.add_dataset("WAN", "wan", default_acl_groups=["network"])
    async with store.engine.begin() as connection:
        await connection.execute(text("ALTER TABLE datasets DROP COLUMN managing_groups"))
    await store.engine.dispose()
    store = MetadataStore(address)
    await store.init()
    assert [d.managing_groups for d in await store.list_datasets()] == [[]]
    await store.engine.dispose()


async def test_a_save_that_says_nothing_about_managers_keeps_them(library):  # noqa: F811
    before = await dataset(library)
    await library.save(["network"])
    after = await library.store.get_dataset(before.id)
    assert after.managing_groups == ["network-owners"] and version(after) != version(before)


async def test_a_form_from_before_a_change_of_managers_is_refused(library):  # noqa: F811
    seen = version(await dataset(library))
    await dataset(library, managing=["others"])
    with pytest.raises(Outdated):
        await library.save(["network", "field"], managing=["network-owners"], seen=seen)
    await library.save(["network", "field"], managing=["others"], seen=seen)  # says what is the case already


async def test_the_page_saves_and_shows_who_manages(page):  # noqa: F811
    response = await page.client.post(page.api, data={**FORM, "groups": ["ops"], "managing": ["wan-owners", "ops-leads"]})
    assert response.status_code == 200
    assert (await page.store.get_dataset(page.dataset.id)).managing_groups == ["wan-owners", "ops-leads"]
    html = (await page.client.get(page.url)).text
    assert re.search(r'name="managing" value="wan-owners" checked', html)
    assert re.search(r'name="groups" value="ops" checked', html) and not re.search(r'name="groups" value="ops-leads" checked', html)
    assert re.search(r"WAN.*?ops.*?wan-owners, ops-leads", words((await page.client.get("/admin/datasets")).text))
    await page.client.post(page.api, data={**FORM, "groups": ["ops"]})
    assert (await page.store.get_dataset(page.dataset.id)).managing_groups == []


@pytest.mark.parametrize("name", ["a,b", "ALL"])
async def test_the_page_refuses_names_that_cannot_work(page, name):  # noqa: F811
    response = await page.client.post(page.api, data={**FORM, "groups": ["ops"], "managing": [name]})
    assert response.status_code == 422 and name in response.json()["detail"]


async def test_the_preview_explains_what_managers_can_do(page):  # noqa: F811
    async def preview(**form):
        return words((await page.client.post(page.api + "/preview", data={**FORM, "groups": ["ops"], **form})).text)
    text = await preview(managing=["wan-owners"])
    assert "People who are in wan-owners and also in ops can add, replace and delete these documents." in text
    assert "wan-owners isn't in Sauron's list of groups" in text
    assert "Only administrators can change these documents." in await preview()
    assert "Nobody can manage it until you choose who can use it." in await preview(groups=[], managing=["wan-owners"])
    assert "Everyone in ops can add, replace and delete these documents." in await preview(managing=["ops"])
