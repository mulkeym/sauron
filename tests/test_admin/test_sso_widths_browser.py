"""Optional real-browser coverage: the pages of single sign-on in wide, middling and narrow windows.

Needs Playwright, like test_playground_markdown_browser.py; skipped without it.
"""
import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.test_admin.test_sign_in import panel  # noqa: F401
from tests.test_admin.test_sso_page import switched_on
from tests.test_admin.test_sso_wizard import desk  # noqa: F401
from tests.test_sso.conftest import ready, store  # noqa: F401

playwright = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.asyncio
SRC = Path(__file__).resolve().parents[2] / "src"
STATIC = {"/admin/static/": SRC / "admin/static", "/my-documents/static/": SRC / "documents_page/static"}
WIDTHS = (1440, 1100, 850, 420)
# What sticks out of a box that scrolls sideways can't be seen without knowing that it is there.
CUT_OFF = """() => [...document.querySelectorAll('.scroll')].filter(e => e.checkVisibility() && e.scrollWidth > e.clientWidth + 1)
  .map(e => `${e.scrollWidth - e.clientWidth} px of: ${e.innerText.slice(0, 60)}`)"""
ONE_LINE = "e => e.getClientRects().length"


async def at_each_width(html, look, address="/admin/page"):
    """What `look(page)` says about a page, for each width. Nothing leaves this computer."""
    def run():
        with playwright.sync_playwright() as pw:
            executable = os.environ.get("SAURON_TEST_BROWSER")
            if not executable and not Path(pw.chromium.executable_path).exists():
                return None
            browser = pw.chromium.launch(executable_path=executable, headless=True)
            page, said = browser.new_page(), {}

            def answer(route):
                path = urlsplit(route.request.url).path
                for start, folder in STATIC.items():
                    if path.startswith(start) and path.endswith(".css"):
                        return route.fulfill(path=str(folder / path.removeprefix(start)))
                return route.fulfill(body=html, content_type="text/html") if path == address else route.abort()
            page.route("**/*", answer)
            for width in WIDTHS:
                page.set_viewport_size({"width": width, "height": 900})
                page.goto("http://sauron.test" + address)
                said[width] = look(page)
            browser.close()
            return said
    said = await asyncio.to_thread(run)
    if said is None:
        pytest.skip("Install Playwright Chromium or set SAURON_TEST_BROWSER")
    return said


async def test_the_list_of_services_shows_its_buttons(desk):  # noqa: F811
    await switched_on(desk)
    html = await desk.page()
    assert await at_each_width(html, lambda page: page.evaluate(CUT_OFF)) == dict.fromkeys(WIDTHS, [])
    assert await at_each_width(html, lambda page: page.get_by_role("link", name="Change").is_visible()) == dict.fromkeys(WIDTHS, True)


async def test_the_names_of_fields_stay_whole(desk):  # noqa: F811
    await desk.connect()
    await desk.try_it()
    html = (await desk.page(f"/{desk.id}/try")).replace("<code>sub</code>", "<code>preferred_username</code>")
    assert "<code>preferred_username</code>" in html
    lines = await at_each_width(html, lambda page: page.get_by_text("preferred_username", exact=True).first.evaluate(ONE_LINE))
    assert lines == dict.fromkeys(WIDTHS, 1)


async def test_my_documents_can_be_left_in_every_window():
    html = (SRC / "documents_page/static/page.html").read_text()

    def look(page):
        page.evaluate("document.querySelector('#me').textContent = 'dana@example.com'; document.querySelector('#leave').hidden = false")
        seen = [page.locator(name) for name in ("#me", "#leave", "#theme", "#files")]
        boxes = [one.is_visible() and one.bounding_box() for one in seen]
        return [bool(box) and box["y"] + box["height"] <= 900 and box["x"] + box["width"] <= page.viewport_size["width"] for box in boxes]
    assert await at_each_width(html, look, "/my-documents/") == dict.fromkeys(WIDTHS, [True] * 4)


async def test_buttons_that_are_links_look_like_buttons():
    """A browser gives links a colour of its own, which differs between light and dark."""
    html = '<!DOCTYPE html><link rel="stylesheet" href="static/page.css"><body class="message"><main><button class="btn">One</button><a class="btn" href="/other">Other</a></main>'
    colours = await at_each_width(html, lambda page: page.evaluate("[...document.querySelectorAll('.btn')].map(e => getComputedStyle(e).color)"), "/my-documents/")
    assert all(one == other for one, other in colours.values()), colours
