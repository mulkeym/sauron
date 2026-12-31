"""A link opens the page once, soon, and only for the person who asked for it."""
import asyncio

import pytest
from sqlalchemy import select

from src.config import settings
from src.db.models import PageAccess
from src.documents_page import links

pytestmark = pytest.mark.asyncio
BASE = "https://chat.example.com/sauron/my-documents/open/"


async def token(store):
    url = await links.new_link(store, "ana@example.com", ["network", "network-owners"])
    assert url.startswith(BASE)
    return url.removeprefix(BASE)


async def test_a_link_opens_one_session_with_the_groups_of_the_message(store):
    link = await token(store)
    assert await links.exists(store, link) and await links.exists(store, link)  # looking doesn't use it
    session = await links.redeem(store, link)
    person = await links.person(store, session)
    assert (person.username, person.groups) == ("ana@example.com", ["network", "network-owners"])
    assert session != link and not await links.exists(store, link) and await links.redeem(store, link) is None


async def test_a_link_is_no_session_and_a_session_no_link(store):
    link = await token(store)
    assert await links.person(store, link) is None
    session = await links.redeem(store, link)
    assert not await links.exists(store, session) and await links.redeem(store, session) is None


async def test_of_two_clicks_at_once_one_wins(store):
    link = await token(store)
    sessions = await asyncio.gather(*(links.redeem(store, link) for _ in range(5)))
    assert len([s for s in sessions if s]) == 1


async def test_links_last_ten_minutes_and_sessions_an_hour(store, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(links.time, "time", lambda: now)
    early, late = await token(store), await token(store)
    now += 599
    session = await links.redeem(store, early)
    now += 2
    assert not await links.exists(store, late) and await links.redeem(store, late) is None
    now += 3595
    assert (await links.person(store, session)).expires_at - now == 3
    now += 3
    assert await links.person(store, session) is None
    await token(store)
    async with store.session_factory() as db:
        assert len(list((await db.execute(select(PageAccess))).scalars())) == 1  # old ones are cleared away


@pytest.mark.parametrize("wrong", ["", "x", "ü" * 43, "a" * 43, "../../admin", "a" * 5000])
async def test_anything_else_opens_nothing(store, wrong):
    await token(store)
    assert not await links.exists(store, wrong)
    assert await links.redeem(store, wrong) is None and await links.person(store, wrong) is None


async def test_the_database_holds_nothing_that_opens_the_page(store):
    link = await token(store)
    async with store.session_factory() as db:
        [row] = (await db.execute(select(PageAccess))).scalars()
    assert link not in str(vars(row))


async def test_a_new_secret_ends_links_and_sessions(store, monkeypatch):
    link, session = await token(store), await links.redeem(store, await token(store))
    monkeypatch.setattr(settings, "figure_link_signing_secret", "another-made-up-secret-for-these-tests")
    assert not await links.exists(store, link) and await links.person(store, session) is None


async def test_the_page_is_off_without_address_or_secret(store, monkeypatch):
    link, session = await token(store), await links.redeem(store, await token(store))
    assert links.enabled()
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    assert not links.enabled() and not await links.exists(store, link) and await links.person(store, session) is None


async def test_links_are_taken_out_of_text(store):
    url = await links.new_link(store, "ana", ["x"])
    text = links.without_links(f"[Open My documents]({url}) or {url}, and https://chat.example.com/sauron/my-documents/ stays.")
    assert url.rsplit("/", 1)[1] not in text
    assert text == "[Open My documents](link removed) or link removed, and https://chat.example.com/sauron/my-documents/ stays."
