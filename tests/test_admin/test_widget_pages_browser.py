"""The widget pages of the control panel in a real browser: what hides and shows, the preview and the check.

Needs Playwright, like test_playground_markdown_browser.py; skipped without it.
"""
import re
import socket

import pytest
import pytest_asyncio

from src.config import settings
from tests.panel import TOKEN
from tests.test_sso.conftest import ready, store  # noqa: F401
from tests.test_widgets.conftest import desk  # noqa: F401
from tests.test_widgets.test_browser import expect, signed, web  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def panel(web, monkeypatch, tmp_path):  # noqa: F811
    from src.admin import settings_catalog as catalog
    before = settings.model_dump()
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "data/settings.json")
    monkeypatch.setattr(settings, "control_panel_address", web.panel)

    async def open_page(path="", **options):
        return await web.visit(f"{web.panel}/admin/widgets{path}", cookies=[{"name": "sauron_session", "value": TOKEN, "url": web.panel}], **options)
    web.open = open_page
    yield web
    for name, value in before.items():
        setattr(settings, name, value)


async def test_choices_show_what_belongs_to_them(panel):
    widget = await signed(panel, datasets=[panel.desk.guides.id, panel.desk.products.id])
    page = await panel.open(f"/{widget.id}")
    guides, products, networks = page.get_by_label("Guides"), page.get_by_label("Products"), page.get_by_label("Networks", exact=True)
    warning = page.get_by_text("Anyone online can then ask questions")
    await expect(guides).to_be_checked()
    await expect(networks).to_be_hidden()
    await page.get_by_label("Anyone, without signing in").check()
    await expect(guides).to_be_disabled()
    await expect(guides).not_to_be_checked()
    await expect(products).to_be_checked()
    await expect(page.get_by_text("1 file, not open without sign-in").first).to_be_visible()
    await expect(networks).to_be_visible()
    await expect(warning).to_be_hidden()
    await page.get_by_label("From anywhere").check()
    await expect(warning).to_be_visible()
    await expect(networks).to_be_hidden()
    await page.get_by_label("People who sign in").check()
    await expect(guides).to_be_checked()
    assert panel.outside == panel.errors == []


async def test_the_preview_follows_what_is_typed(panel):
    widget = await signed(panel)
    page = await panel.open(f"/{widget.id}", viewport={"width": 1400, "height": 900})
    chat = page.frame_locator(".chat-frame")
    await expect(chat.get_by_text("Ask me about branches.")).to_be_visible()
    await page.get_by_label("Title").fill('Help "<b>now</b>"')
    await expect(chat.get_by_role("heading", name='Help "<b>now</b>"')).to_be_visible()
    await page.get_by_label("Greeting").fill("Another greeting")
    await expect(chat.get_by_text("Another greeting")).to_be_visible()
    await page.get_by_label("Color", exact=True).fill("#ffcc00")
    button = chat.get_by_role("button", name="Sign in to ask")
    await expect(button).to_have_css("background-color", "rgb(255, 204, 0)")
    await expect(button).to_have_css("color", "rgb(11, 11, 11)")
    await expect(page.locator(".launch")).to_have_css("background-color", "rgb(255, 204, 0)")
    await page.get_by_label("Anyone, without signing in").check()
    await page.get_by_label("Suggested questions").fill("Which port?\n\nWhich cable?")
    await expect(chat.get_by_role("button", name="Which cable?")).to_be_visible()
    await expect(chat.get_by_label("Your question")).to_be_disabled()
    await page.locator("#theme").select_option("dark")
    await expect(chat.locator("html")).to_have_attribute("data-theme", "dark")
    await page.get_by_label("Eye of Sauron").check()
    await expect(page.locator(".launch img")).to_be_visible()
    await expect(page.locator(".launch svg")).to_be_hidden()
    await page.get_by_label("Bottom left").check()
    launch, frame = await page.locator(".launch").bounding_box(), await page.locator(".chat-frame").bounding_box()
    assert abs(launch["x"] - frame["x"]) < 2
    assert panel.desk.query.calls == [] and panel.outside == panel.errors == []


async def test_saving_and_switching_off_with_unsaved_changes(panel):
    widget = await signed(panel)
    page = await panel.open(f"/{widget.id}")
    await page.get_by_label("Greeting").fill("Changed")
    await page.get_by_role("button", name="Save changes").click()
    await expect(page.get_by_text("Saved.", exact=True)).to_be_visible()
    await expect(page.get_by_label("Greeting")).to_have_value("Changed")
    await page.get_by_label("Greeting").fill("Not saved")
    await page.get_by_role("button", name="Switch off").click()
    await expect(page.get_by_role("dialog")).to_contain_text("isn't saved yet")
    await page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    assert (await panel.desk.widgets.get(panel.desk.store, widget.id)).on
    await page.get_by_role("button", name="Save changes").click()
    await expect(page.get_by_text("Saved.", exact=True)).to_be_visible()
    await page.get_by_role("button", name="Switch off").click()
    await expect(page.get_by_text("Switched off.")).to_be_visible()
    await page.get_by_role("button", name="Delete widget").click()
    await page.get_by_role("dialog").get_by_role("button", name="Delete").click()
    await expect(page.get_by_text("No widgets yet.")).to_be_visible()
    assert panel.errors == []


async def test_checking_an_address(panel, monkeypatch):
    page = await panel.open()
    field, check = page.get_by_label("Address where visitors' browsers reach Sauron"), page.get_by_role("button", name="Check")
    await check.click()
    await expect(page.get_by_text(f"Sauron answers at {panel.sauron}/sauron, and sees you at 127.0.0.1")).to_be_visible()
    await field.fill(panel.panel + "/widgets/")
    await expect(page.get_by_text("Sauron answers at")).to_have_count(0)
    await check.click()
    await expect(page.get_by_text(f"Sauron answers at {panel.panel}, and sees you")).to_be_visible()
    await field.fill(panel.portal)
    await check.click()
    await expect(page.get_by_text(f"Something answers at {panel.portal}, but it doesn't pass on /widgets to this Sauron.")).to_be_visible()
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        nobody = f"http://portal.localhost:{free.getsockname()[1]}"
    await field.fill(nobody)
    await check.click()
    await expect(page.get_by_text(f"Your browser can't reach {nobody}.")).to_be_visible()
    await field.fill("sauron")
    await check.click()
    await expect(page.get_by_text("Enter an address that begins with https:// first.")).to_be_visible()
    await expect(page.get_by_text("This address isn't encrypted (http).")).to_be_hidden()


async def test_a_proxy_that_sauron_does_not_know_is_named(panel, monkeypatch):
    page = await panel.open()

    async def through_a_proxy(route):
        await route.continue_(headers={**route.request.headers, "x-forwarded-for": "203.0.113.9"})
    await page.route("**/widgets/check?*", through_a_proxy)
    await page.get_by_role("button", name="Check").click()
    await expect(page.get_by_text(re.compile("You came through a proxy at 127.0.0.1 that Sauron doesn't know."))).to_be_visible()
    settings.trusted_proxies = "127.0.0.1"
    await page.get_by_role("button", name="Check").click()
    await expect(page.get_by_text("sees you at 203.0.113.9")).to_be_visible()
    await expect(page.get_by_text("You came through a proxy")).to_have_count(0)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    await page.get_by_role("button", name="Check").click()
    await expect(page.get_by_text("so visitors can claim any address.")).to_be_visible()
    await expect(page.get_by_text("sees you at")).to_have_count(0)


async def test_code_for_websites_and_for_sharepoint(panel):
    widget = await signed(panel)
    page = await panel.open(f"/{widget.id}")
    await expect(page.get_by_text("data-widget=")).to_be_visible()
    await expect(page.get_by_text("Add an Embed web part")).to_be_hidden()
    await page.get_by_role("button", name="SharePoint").click()
    await expect(page.get_by_text("Add an Embed web part")).to_be_visible()
    await expect(page.get_by_text("data-widget=")).to_be_hidden()
    await page.get_by_role("button", name="Copy").click()
    await expect(page.get_by_role("button", name="Copied")).to_be_visible()


@pytest.mark.parametrize("width", [1440, 1100, 850, 400])
async def test_nothing_sticks_out(panel, width):
    widget = await signed(panel, sites="https://a-long-name-of-a-website.departments.example.org\nhttps://b.example.org")
    for path in ("", f"/{widget.id}"):
        page = await panel.open(path, viewport={"width": width, "height": 900})
        for name in (None, "Anyone, without signing in") if path else (None,):
            if name:
                await page.get_by_label(name).check()
            out = await page.evaluate("""() => { const main = document.querySelector('.page'); return [document.documentElement.scrollWidth - innerWidth, main.scrollWidth - main.clientWidth]; }""")
            assert max(out) <= 0, (path, name)
        if path and width <= 1240:
            await expect(page.locator("#preview")).to_be_hidden()
            await page.get_by_role("button", name="Preview", exact=True).click()
            await expect(page.frame_locator(".chat-frame").get_by_text("Ask me about branches.")).to_be_visible()
            await page.get_by_role("button", name="Close the preview").click()
            await expect(page.locator("#preview")).to_be_hidden()


async def test_opening_a_dataset_shows_what_that_means(panel, monkeypatch):
    """And "My documents" says it before somebody adds a file."""
    from types import SimpleNamespace

    from src.admin import routes
    from src.db.schema_registry import SchemaRegistry
    from src.documents_page import links, routes as documents_page
    monkeypatch.setattr(routes, "get_vector_store", lambda: SimpleNamespace(synchronize_document_acl=lambda ids, groups: None))
    monkeypatch.setattr(routes, "get_schema_registry", SchemaRegistry)
    monkeypatch.setattr(documents_page, "get_metadata_store", lambda: panel.desk.store)
    page = await panel.open(f"/../datasets/{panel.desk.guides.id}")
    everyone, effect = page.get_by_label("Open to everyone"), page.locator("#effect")
    await expect(effect.get_by_text("No widget without sign-in can search this dataset.")).to_be_visible()
    await everyone.check()
    await expect(effect.get_by_text("1 of 1 file can be read by anyone who reaches a widget")).to_be_visible()
    await expect(effect.get_by_text("Everyone gains access to 1 document.")).to_be_visible()
    groups = page.locator('.group-choice[data-field="groups"]')
    await groups.get_by_label("Another group").fill("@everyone")
    await groups.get_by_role("button", name="Add group").click()
    await expect(groups.get_by_text("tick “Open to everyone”")).to_be_visible()
    await page.locator('.group-choice[data-field="managing"]').get_by_label("field").check()
    await page.get_by_role("button", name="Save changes").click()
    await expect(page.get_by_text("Saved.", exact=True)).to_be_visible()
    await expect(everyone).to_be_checked()

    page = await panel.visit(await links.new_link(panel.desk.store, "dana", ["field"]))
    await page.get_by_role("button", name="Continue").click()
    await expect(page.get_by_text("Open to everyone. People get answers from these files without signing in, so add only files that anyone may read.")).to_be_visible()
    assert panel.errors == []
