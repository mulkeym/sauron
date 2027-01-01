"""Chats on a website, in a real browser. The website and Sauron have addresses of their own, as they do outside of tests.

Needs Playwright, like tests/test_admin/test_playground_markdown_browser.py; skipped without it.
"""
import asyncio
import contextlib
import io
import os
import re
import socket
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlencode, urlsplit

import pytest
import pytest_asyncio
from PIL import Image

from src.config import settings
from src.db.models import SignedIn
from src.figures import storage
from src.generation.rag_chain import RAGResponse
from src.widgets import limits
from tests.test_sso.standin import ADDRESS as LOGIN
from tests.test_widgets.test_answers import cite
from tests.test_widgets.test_pictures import draw

playwright = pytest.importorskip("playwright.async_api")
expect = playwright.expect
pytestmark = pytest.mark.asyncio
PATIENCE = 10_000  # ms; for a busy computer
HEAD = '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Portal</title>{head}</head><body><h1>Portal</h1>{body}</body></html>'


@pytest_asyncio.fixture
async def web(desk, monkeypatch):
    """Sauron behind a proxy that passes on /sauron, its control panel without one, two websites, and a browser."""
    import uvicorn
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    sauron, portal, other, login, panel = (f"http://{name}.localhost:{port}" for name in ("sauron", "portal", "other", "login", "panel"))
    monkeypatch.setattr(settings, "figure_public_base_url", sauron + "/sauron")
    pages, login_headers = {}, {}

    def to_the_login(send):
        """The made-up service has an address that no browser can reach. Here it is a page of this server."""
        async def changed(message):
            if message["type"] == "http.response.start":
                message["headers"] = [(k, v.replace(LOGIN.encode(), login.encode()) if k.lower() == b"location" else v) for k, v in message["headers"]]
            await send(message)
        return changed

    async def everything(scope, receive, send):
        if scope["type"] != "http":
            return
        host = dict(scope["headers"]).get(b"host", b"").decode().split(".")[0]
        if host == "sauron" and scope["path"].startswith("/sauron/"):
            return await desk.app({**scope, "path": scope["path"][7:], "raw_path": scope["raw_path"][7:]}, receive, to_the_login(send))
        if host == "panel":
            return await desk.app(scope, receive, send)
        html, headers = pages.get(scope["path"], ("", {})) if host in ("portal", "other") else ("", {})
        if host == "login" and scope["path"] == "/authorize":
            asked = scope["query_string"].decode()
            back = unquote(re.search(r"redirect_uri=([^&]+)", asked)[1])
            html, headers = f'<title>Company</title><a href="{back}?{urlencode(desk.ready.there.sign_in(f"{LOGIN}/authorize?{asked}"))}">Continue as Dana</a>', login_headers
        await send({"type": "http.response.start", "status": 200 if html else 404,
                    "headers": [(b"content-type", b"text/html; charset=utf-8"), *((k.lower().encode(), v.encode()) for k, v in headers.items())]})
        await send({"type": "http.response.body", "body": html.encode()})
    server = uvicorn.Server(uvicorn.Config(everything, host="127.0.0.1", port=port, log_level="warning", lifespan="off", proxy_headers=False))
    running = asyncio.create_task(server.serve())
    code = f'<script src="{sauron}/sauron/widgets/chat.js" data-widget="field-help" async></script>'
    frame = f'<iframe src="{sauron}/sauron/widgets/field-help" title="Help" width="400" height="640"></iframe>'

    def website(path="/", head="", body=code, **headers):
        pages[path] = (HEAD.format(head=head, body=body), {k.replace("_", "-"): v for k, v in headers.items()})
        return portal + path
    async with playwright.async_playwright() as pw:
        executable = os.environ.get("SAURON_TEST_BROWSER")
        if not executable and not Path(pw.chromium.executable_path).exists():
            server.should_exit = True
            await running
            pytest.skip("Install Playwright Chromium or set SAURON_TEST_BROWSER")
        browser = await pw.chromium.launch(executable_path=executable, headless=True)
        outside, errors = [], []

        async def visit(url=None, script="", cookies=(), **options):
            context = await browser.new_context(**{"viewport": {"width": 1200, "height": 900}, **options})
            context.set_default_timeout(PATIENCE)
            await context.add_cookies(list(cookies))
            if script:
                await context.add_init_script(script)

            async def go(route):
                address = route.request.url
                if urlsplit(address).netloc in (urlsplit(a).netloc for a in (sauron, portal, other, login, panel)) or address.startswith(("data:", "blob:")):
                    return await route.continue_()
                outside.append(address)
                await route.abort()
            await context.route("**/*", go)
            page = await context.new_page()
            context.on("console", lambda said: errors.append(said.text) if said.type == "error" else None)
            context.on("weberror", lambda error: errors.append(str(error.error)))
            await page.goto(url or website())
            return page

        async def chat(page, kind="button"):
            """The frame of the chat, opened."""
            if kind == "button":
                await page.get_by_role("button", name="Field help", exact=True).click()
            return page.frame_locator("iframe")
        yield SimpleNamespace(desk=desk, sauron=sauron, portal=portal, other=other, panel=panel, website=website, visit=visit, chat=chat, code=code, frame=frame, outside=outside, errors=errors, login_headers=login_headers)
        await browser.close()
    server.should_exit = True
    await running


async def anyone(web, **changes):
    return await web.desk.widget(**{"who": "anyone", "datasets": [web.desk.products.id], "from_where": "anywhere", "title": "Field help", "greeting": "Ask me about the products.",
                                    "questions": "How do I reset it?", "sites": web.portal, **changes})


async def ask(frame, text="Which port?"):
    await frame.get_by_label("Your question").fill(text)
    await frame.get_by_label("Your question").press("Enter")


def answered(text="Port 1 is the uplink [E7].", **more):
    return RAGResponse(answer=text, **{"citations": [cite("E7", page=4, snippet="Port 1: WAN")], "query_type": "retrieval", **more})


# The button of a website

async def test_the_button_opens_and_closes_the_chat(web):
    await anyone(web)
    page = await web.visit()
    button = page.get_by_role("button", name="Field help", exact=True)
    await expect(button).to_have_attribute("aria-expanded", "false")
    assert await page.locator("iframe").count() == 0, "Nothing is loaded before somebody wants to ask"
    frame = await web.chat(page)
    await expect(frame.get_by_text("Ask me about the products.")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_be_focused()
    box, launch = await page.locator("iframe").bounding_box(), await page.get_by_role("button", name="Close the chat").bounding_box()
    assert (box["width"], box["height"]) == (400, 640) and box["x"] + box["width"] == launch["x"] + launch["width"] == 1200 - 24
    assert box["y"] + box["height"] == 900 - 98 and launch["y"] + launch["height"] == 900 - 24
    await frame.get_by_label("Your question").press("Escape")
    await expect(page.locator("iframe")).to_be_hidden()
    await expect(button).to_be_focused()
    await button.click()
    await frame.get_by_role("button", name="Close").click()
    await expect(page.locator("iframe")).to_be_hidden()
    assert web.outside == web.errors == []


async def _held(web, what):
    """A page on which one address doesn't answer until the event is set, as over a slow connection."""
    page, go_on = await web.visit(web.website("/empty", body="")), asyncio.Event()

    async def wait(route):
        await go_on.wait()
        await route.fallback()
    await page.route(what, wait)
    await page.goto(web.website())
    return page, go_on


async def test_the_bubble_stands_in_until_the_eye_is_there(web):
    await anyone(web, picture="eye")
    page, go_on = await _held(web, "**/eye.svg")
    button = page.get_by_role("button", name="Field help", exact=True)
    await expect(button.locator("svg")).to_be_visible()
    await expect(button).not_to_have_class("eye")
    go_on.set()
    await expect(button.locator("img")).to_be_visible()
    await expect(button).to_have_class("eye")
    assert web.errors == []


async def test_a_picture_of_your_own_takes_the_place_of_the_eye(web, monkeypatch, tmp_path):
    from src import branding
    monkeypatch.setattr(branding, "PLACE", tmp_path / "picture.png")
    monkeypatch.setattr(settings, "brand_name", "Northwind")
    Image.new("RGB", (300, 200), "navy").save(made := io.BytesIO(), "PNG")
    branding.keep(branding.fitted(made.getvalue()))
    try:
        await anyone(web, picture="eye")
        page = await web.visit()
        picture = page.locator("button img")
        await expect(picture).to_be_visible()
        assert re.search(r"/sauron/widgets/static/brand\.png\?v=\w+$", await picture.get_attribute("src"))
        assert await picture.evaluate("e => [e.naturalWidth, getComputedStyle(e).marginTop]") == [branding.SIDE, "0px"]
        chat = await web.chat(page)
        await expect(chat.locator("header img")).to_be_visible()
        assert await chat.locator("header img").evaluate("e => e.naturalWidth") == branding.SIDE
    finally:
        branding.keep(None)


async def test_opening_a_slow_chat_says_nothing_in_the_console(web):
    await anyone(web)
    page, go_on = await _held(web, "**/widgets/field-help")
    said = []
    page.on("console", lambda message: said.append(message.text))
    frame = await web.chat(page)
    await expect(page.locator("iframe")).to_be_visible()
    go_on.set()
    await expect(frame.get_by_label("Your question")).to_be_focused()
    assert said == []


async def test_a_question_with_everything(web):
    await anyone(web)
    query = web.desk.query
    query.result = answered("Hold the button **10 seconds** [E7].\n\n| Light | Meaning |\n|---|---|\n| white | ready |", warnings=["2 of 30 files couldn't be read: a.pdf, b.pdf."])
    query.go.clear()
    page = await web.visit()
    frame = await web.chat(page)
    await frame.get_by_role("button", name="How do I reset it?").click()
    await expect(frame.get_by_text("Checking quotes and sources")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_be_disabled()
    await expect(frame.get_by_role("button", name="Send")).to_be_disabled()
    await expect(frame.locator(".steps .now")).to_have_count(1)
    query.go.set()
    await expect(frame.locator(".answer strong")).to_have_text("10 seconds")
    await expect(frame.locator(".steps")).to_have_count(0)
    await expect(frame.get_by_role("cell", name="ready")).to_be_visible()
    await expect(frame.get_by_text("2 of 30 files couldn't be read: a.pdf, b.pdf.")).to_be_visible()
    await expect(frame.get_by_text("Port 1: WAN")).to_be_hidden()
    await frame.get_by_role("button", name="Source 1").click()
    await expect(frame.get_by_text("Port 1: WAN")).to_be_visible()
    await ask(frame, "And then?")
    await expect(frame.locator(".answer")).to_have_count(2)
    sent = query.calls[1]["conversation"]
    assert [m["role"] for m in sent] == ["user", "assistant"] and sent[0]["content"] == "How do I reset it?" and "[1]" in sent[1]["content"] and "#source" not in sent[1]["content"]
    await frame.get_by_role("button", name="New chat").click()
    await expect(frame.locator(".answer")).to_have_count(0)
    await ask(frame, "Something else")
    await expect(frame.locator(".answer")).to_have_count(1)
    assert query.calls[2]["conversation"] == []
    assert web.outside == web.errors == []


async def _with_a_diagram(web, monkeypatch, tmp_path):
    """The answer has a diagram. Requests for it wait until the events are set, or fail while the list isn't empty."""
    monkeypatch.setattr(storage, "FIGURE_ROOT", tmp_path / "figures")
    await anyone(web)
    web.desk.query.result = answered("Wire it like this [E7].", images=[await draw(web.desk, "manual")])
    page = await web.visit()
    asked, held = [], {"small": asyncio.Event(), "large": asyncio.Event()}
    failing = []

    async def picture(route):
        size = re.search(r"size=(\w+)", route.request.post_data)[1]
        asked.append(size)
        if failing:
            return await route.abort(failing.pop())
        await held[size].wait()
        await route.fallback()
    await page.route("**/field-help/picture", picture)
    return SimpleNamespace(page=page, frame=await web.chat(page), asked=asked, held=held, failing=failing)


async def test_the_answer_doesnt_wait_for_its_pictures(web, monkeypatch, tmp_path):
    there = await _with_a_diagram(web, monkeypatch, tmp_path)
    frame = there.frame
    await ask(frame)
    await expect(frame.get_by_text("Loading the picture")).to_be_visible()
    await expect(frame.get_by_text("Wiring of a branch")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_be_enabled()
    there.held["small"].set()
    picture = frame.get_by_role("img", name="Wiring of a branch")
    await expect(picture).to_have_js_property("naturalWidth", 857)
    await expect(frame.get_by_text("Loading the picture")).to_have_count(0)
    assert there.asked == ["small"] and web.outside == web.errors == []


async def test_the_large_picture_comes_when_somebody_wants_it(web, monkeypatch, tmp_path):
    there = await _with_a_diagram(web, monkeypatch, tmp_path)
    frame = there.frame
    there.held["small"].set()
    await ask(frame)
    await frame.get_by_role("button", name="Enlarge: Wiring of a branch").click()
    dialog = frame.get_by_role("dialog")
    await expect(dialog.get_by_role("img")).to_have_js_property("naturalWidth", 857)  # until then
    await expect(dialog.get_by_text("Loading the large picture")).to_be_visible()
    size = "image => [image.offsetWidth, image.offsetHeight]"
    before = await dialog.get_by_role("img").evaluate(size)
    there.held["large"].set()
    await expect(dialog.get_by_role("img")).to_have_js_property("naturalWidth", 2000)
    assert before == await dialog.get_by_role("img").evaluate(size) == [2000, 1400]  # nothing jumps
    await expect(dialog.get_by_text("Loading the large picture")).to_be_hidden()
    await there.page.keyboard.press("Escape")
    await expect(dialog).to_be_hidden()
    await expect(there.page.locator("iframe")).to_be_visible()
    await frame.get_by_role("button", name="Enlarge: Wiring of a branch").click()
    await expect(dialog.get_by_role("img")).to_have_js_property("naturalWidth", 2000)
    assert there.asked == ["small", "large"] and web.outside == web.errors == []


async def test_a_picture_that_doesnt_come_says_so_and_can_be_fetched_again(web, monkeypatch, tmp_path):
    there = await _with_a_diagram(web, monkeypatch, tmp_path)
    frame = there.frame
    there.held["small"].set()
    there.failing.append("connectionreset")
    await ask(frame)
    await expect(frame.get_by_text("This picture couldn't be loaded.")).to_be_visible()
    await frame.get_by_role("button", name="Try again").click()
    await expect(frame.get_by_role("img", name="Wiring of a branch")).to_be_visible()
    there.failing.append("connectionreset")
    await frame.get_by_role("button", name="Enlarge: Wiring of a branch").click()
    await expect(frame.get_by_text("The large picture couldn't be loaded. This is the small one.")).to_be_visible()


async def test_pictures_are_there_again_on_the_next_page(web, monkeypatch, tmp_path):
    there = await _with_a_diagram(web, monkeypatch, tmp_path)
    there.held["small"].set()
    await ask(there.frame)
    await expect(there.frame.get_by_role("img", name="Wiring of a branch")).to_be_visible()
    await there.page.goto(web.website("/next"))
    frame = await web.chat(there.page)
    await expect(frame.get_by_role("img", name="Wiring of a branch")).to_have_js_property("naturalWidth", 857)
    await web.desk.store.put_figures("manual", [])  # read again meanwhile, and the diagram is another one
    await there.page.goto(web.website("/third"))
    await expect((await web.chat(there.page)).get_by_text("This picture isn't available any more.")).to_be_visible()


async def test_a_chat_outlives_a_change_of_page_and_ends_with_the_tab(web):
    await anyone(web)
    page = await web.visit()
    await ask(await web.chat(page))
    await expect(page.frame_locator("iframe").locator(".answer")).to_contain_text("Port 1")
    await page.goto(web.website("/next"))
    frame = await web.chat(page)
    await expect(frame.locator(".answer")).to_contain_text("Port 1")
    await ask(frame, "And?")
    await expect(frame.locator(".answer")).to_have_count(2)
    assert len(web.desk.query.calls[1]["conversation"]) == 2
    new = await web.visit()
    await expect((await web.chat(new)).get_by_text("Ask me about the products.")).to_be_visible()


# What can go wrong

async def test_what_goes_wrong_is_said_and_the_question_stays(web):
    await anyone(web, per_person=2)
    query = web.desk.query
    page = await web.visit()
    frame = await web.chat(page)
    query.error = RuntimeError("secret detail")
    await ask(frame, "First question")
    await expect(frame.get_by_role("alert")).to_be_visible()
    await expect(frame.get_by_role("alert")).not_to_contain_text("secret")
    await expect(frame.get_by_label("Your question")).to_have_value("First question")
    query.error = None
    await frame.get_by_label("Your question").press("Enter")
    await expect(frame.locator(".answer")).to_have_count(1)
    await expect(frame.get_by_role("alert")).to_have_count(0)
    assert query.calls[1]["conversation"] == [], "What had no answer isn't part of the chat"
    await ask(frame, "Third question")
    await expect(frame.get_by_role("alert")).to_have_text(re.compile(r"^You have asked 2 questions in the last hour\. You can ask again at \d{1,2}:\d\d [AP]M\.$"))
    await expect(frame.get_by_label("Your question")).to_have_value("Third question")
    await expect(frame.locator(".answer")).to_have_count(1)


async def test_a_cut_connection_is_no_answer(web, monkeypatch):
    from src.widgets import answers

    async def cut(*args):
        yield answers._event(type="step", key="begin", text="Reading your question")
    await anyone(web)
    monkeypatch.setattr(answers, "stream", cut)
    frame = await web.chat(await web.visit())
    await ask(frame)
    await expect(frame.get_by_role("alert")).to_contain_text("The connection ended before the answer was there")
    await expect(frame.locator(".answer")).to_have_count(0)


async def test_waiting_in_line(web):
    widget = await anyone(web, at_once=1)
    web.desk.query.go.clear()
    async with contextlib.AsyncExitStack() as others:
        await others.enter_async_context(limits.turn(widget.id, 1, 20, lambda n: None))
        frame = await web.chat(await web.visit())
        await ask(frame)
        await expect(frame.get_by_text("Others are asking right now. You are number 1 in line.")).to_be_visible()
    await expect(frame.get_by_text("Others are asking right now")).to_have_count(0)
    await expect(frame.get_by_text("Reading your question")).to_be_visible()
    await frame.get_by_role("button", name="New chat").click()
    for _ in range(100):
        if web.desk.query.cancelled:
            break
        await asyncio.sleep(.05)
    assert web.desk.query.cancelled, "Nobody waits for it any more"


async def test_a_widget_that_is_switched_off(web):
    widget = await anyone(web)
    page = await web.visit()
    frame = await web.chat(page)
    await expect(frame.get_by_label("Your question")).to_be_visible()
    await web.desk.widgets.switch(web.desk.store, "ana", widget.id, False)
    await ask(frame)
    await expect(frame.get_by_role("alert")).to_contain_text("This chat isn't available any more.")
    await page.reload()
    await page.wait_for_load_state("networkidle")
    assert await page.get_by_role("button", name="Field help").count() == 0


# Websites

async def test_only_on_listed_sites(web):
    await anyone(web)
    web.website("/framed", body=web.frame)
    page = await web.visit(web.portal + "/framed")
    await expect(page.frame_locator("iframe").get_by_text("Ask me about the products.")).to_be_visible()
    await expect(page.frame_locator("iframe").get_by_role("button", name="Close")).to_be_hidden()
    assert await page.evaluate("document.activeElement === document.body"), "A page with a frame in it keeps its place"
    page = await web.visit(web.other + "/framed")
    await page.wait_for_load_state("networkidle")
    assert await page.frame_locator("iframe").get_by_text("Ask me about the products.").count() == 0
    assert any("frame-ancestors" in e for e in web.errors)


@pytest.mark.parametrize("where", ["twice", "head"])
async def test_wherever_the_code_is_pasted_there_is_one_button(web, where):
    await anyone(web)
    page = await web.visit(web.website(head=web.code if where == "head" else "", body=web.code * 2 if where == "twice" else ""))
    await expect(page.get_by_role("button", name="Field help", exact=True)).to_have_count(1)
    await page.wait_for_load_state("networkidle")
    assert await page.get_by_role("button").count() == 1 and web.errors == []


async def test_websites_with_a_strict_policy(web):
    await anyone(web, picture="eye")
    allowed = f"default-src 'none'; script-src {web.sauron}; connect-src {web.sauron}; frame-src {web.sauron}; require-trusted-types-for 'script'"
    page = await web.visit(web.website(Content_Security_Policy=allowed))
    await expect(page.locator("button svg")).to_be_visible()  # Pictures aren't allowed here, so it isn't the eye.
    await expect((await web.chat(page)).get_by_text("Ask me about the products.")).to_be_visible()
    box = await page.get_by_role("button", name="Close the chat").bounding_box()
    assert (box["width"], box["height"]) == (60, 60), "Its look doesn't need a permission"
    for missing in ("connect-src", "frame-src"):
        page = await web.visit(web.website("/" + missing, Content_Security_Policy=allowed.replace(f"{missing} {web.sauron}", f"{missing} 'none'")))
        said = []
        page.on("console", lambda message: said.append(message.text))
        await page.reload()
        await page.wait_for_load_state("networkidle")
        if missing == "frame-src":
            await web.chat(page)
        for _ in range(100):
            if any(s.startswith("Sauron chat:") for s in said):
                break
            await asyncio.sleep(.05)
        note = next(s for s in said if s.startswith("Sauron chat:"))
        assert web.sauron in note and missing in note


async def test_the_websites_style_stays_outside(web):
    await anyone(web)
    wild = "<style>* { color: red !important; font-size: 40px !important; } button { display: none !important; } iframe { width: 10px !important; } div { position: static !important; transform: scale(2); }</style>"
    page = await web.visit(web.website(head=wild))
    await web.chat(page)
    assert (await page.locator("iframe").bounding_box())["width"] == 400


# Signing in

async def sign_in(page, frame, name="Sign in to ask"):
    async with page.expect_popup() as opened:
        await frame.get_by_role("button", name=name).click()
    window = await opened.value
    await window.get_by_role("link", name="Continue as Dana").click()
    return window


async def signed(web, **changes):
    return await web.desk.widget(**{"title": "Field help", "greeting": "Ask me about branches.", "sites": web.portal, **changes})


async def test_signing_in_through_the_small_window(web):
    await signed(web)
    page = await web.visit()
    frame = await web.chat(page)
    await expect(frame.get_by_text("Your company's sign-in opens in a small window.")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_be_hidden()
    window = await sign_in(page, frame)
    await expect(frame.get_by_text("Signed in as dana@example.org")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_be_focused()
    for _ in range(100):
        if window.is_closed():
            break
        await asyncio.sleep(.05)
    assert window.is_closed()
    await ask(frame)
    await expect(frame.locator(".answer")).to_contain_text("Port 1")
    await page.reload()
    frame = await web.chat(page)
    await expect(frame.get_by_text("Signed in as dana@example.org")).to_be_visible()
    await frame.get_by_role("button", name="Sign out").click()
    await expect(frame.get_by_role("button", name="Sign in to ask")).to_be_visible()
    await expect(frame.locator(".answer")).to_have_count(0)
    await page.reload()
    await expect((await web.chat(page)).get_by_role("button", name="Sign in to ask")).to_be_visible()
    assert web.outside == web.errors == []


async def test_a_session_that_ends_while_somebody_asks(web):
    from sqlalchemy import text
    await signed(web)
    page = await web.visit()
    frame = await web.chat(page)
    await sign_in(page, frame)
    await ask(frame, "First")
    await expect(frame.locator(".answer")).to_have_count(1)
    async with web.desk.store.engine.begin() as db:
        await db.execute(text(f"DELETE FROM {SignedIn.__tablename__}"))
    await ask(frame, "Second")
    await expect(frame.get_by_text("You are signed out. Sign in again to go on.")).to_be_visible()
    await expect(frame.locator(".answer")).to_have_count(1)
    await sign_in(page, frame, "Sign in again")
    await expect(frame.get_by_text("Signed in as dana@example.org")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_have_value("Second")
    await frame.get_by_label("Your question").press("Enter")
    await expect(frame.locator(".answer")).to_have_count(2)
    assert len(web.desk.query.calls[-1]["conversation"]) == 2


async def test_without_a_way_back_the_chat_goes_on_in_the_window(web):
    await signed(web)
    web.login_headers["Cross-Origin-Opener-Policy"] = "same-origin"
    page = await web.visit()
    window = await sign_in(page, await web.chat(page))
    await expect(window.get_by_text("Signed in as dana@example.org")).to_be_visible()
    await window.get_by_label("Your question").fill("Which port?")
    await window.get_by_label("Your question").press("Enter")
    await expect(window.locator(".answer")).to_contain_text("Port 1")
    assert "code" not in window.url


async def test_a_browser_that_stops_small_windows(web):
    await signed(web)
    page = await web.visit(script="window.open = () => null")
    frame = await web.chat(page)
    await frame.get_by_role("button", name="Sign in to ask").click()
    async with page.expect_popup() as opened:
        await frame.get_by_role("link", name="Open the sign-in").click()
    await (await opened.value).get_by_role("link", name="Continue as Dana").click()
    await expect(frame.get_by_text("Signed in as dana@example.org")).to_be_visible()


async def test_a_browser_that_keeps_nothing_for_frames(web):
    await signed(web)
    page = await web.visit(script="if (window !== top) Object.defineProperty(window, 'sessionStorage', {get() { throw new DOMException('denied', 'SecurityError'); }})")
    frame = await web.chat(page)
    await sign_in(page, frame)
    await ask(frame)
    await expect(frame.locator(".answer")).to_contain_text("Port 1")
    await page.reload()
    await expect((await web.chat(page)).get_by_role("button", name="Sign in to ask")).to_be_visible()
    assert web.errors == []


async def test_somebody_without_access_gets_something_to_pass_on(web):
    web.desk.ready.there.person["groups"] = ["/wiki"]
    await signed(web)
    page = await web.visit()
    frame = await web.chat(page)
    await sign_in(page, frame)
    await expect(frame.get_by_text("Groups at Keycloak: /wiki")).to_be_visible()
    await expect(frame.get_by_label("Your question")).to_be_hidden()
    web.desk.ready.there.person["groups"] = ["/network"]
    async with page.expect_popup() as opened:
        await frame.get_by_role("button", name="Use another account").click()
    window = await opened.value
    await window.wait_for_url(re.compile("prompt=login"))
    await window.get_by_role("link", name="Continue as Dana").click()
    await expect(frame.get_by_label("Your question")).to_be_visible()


# What a document may contain

async def test_nothing_in_a_document_runs_or_calls_anybody(web):
    await anyone(web)
    web.desk.query.result = answered("""Look <img src="https://evil.example/a.png" onerror="parent.hit=1"><script>window.hit = 1</script> ![out](https://evil.example/b.png)
[run](javascript:window.hit=1) [data](data:text/html,x) [fine](https://docs.example.org/x) [1](#source-1)

<iframe src="https://evil.example"></iframe> <style>body { display: none }</style> <a href="https://evil.example/c" onclick="x()">raw</a> [E7]

![fake](picture-9) ![fake](picture-0)""", citations=[cite("E7", page=4, snippet="<img src=https://evil.example/d.png><b>bold</b>")])
    frame = await web.chat(await web.visit())
    await ask(frame, "<b>mine</b>")
    await expect(frame.locator(".answer")).to_contain_text("<script>window.hit = 1</script>")
    await expect(frame.locator(".mine")).to_have_text("<b>mine</b>")
    await frame.get_by_role("button", name="Source 1").first.click()
    await expect(frame.get_by_text("<b>bold</b>")).to_be_visible()
    links = await frame.locator(".answer a").evaluate_all("all => all.map(a => [a.textContent, a.href, a.target, a.rel])")
    assert ["fine", "https://docs.example.org/x", "_blank", "noopener noreferrer"] in links
    assert not [link for link in links if link[1] and not link[1].startswith("https://")]
    assert await frame.locator(".answer img, .answer iframe, .answer script, .answer style").count() == 0
    assert await frame.locator("body").evaluate("() => window.hit") is None
    assert web.outside == web.errors == []


# Sizes and colours

async def test_narrow_windows(web):
    await anyone(web, questions="A question that is long enough to need more than a single line here?")
    web.desk.query.result = answered("| " + " | ".join("Column with a long name" for _ in range(6)) + " |\n" + "|---" * 6 + "|\n| " + " | ".join("x" * 30 for _ in range(6)) + " |\n\n" + "y" * 300 + " [E7]")
    page = await web.visit(viewport={"width": 360, "height": 640}, is_mobile=True, has_touch=True)
    frame = await web.chat(page)
    await expect(frame.get_by_label("Your question")).to_be_visible()
    assert await page.locator("iframe").bounding_box() == {"x": 0, "y": 0, "width": 360, "height": 640}
    await expect(page.get_by_role("button", name="Close the chat")).to_be_hidden()
    await ask(frame, "z" * 200)
    await expect(frame.locator(".answer")).to_have_count(1)
    assert await frame.locator("html").evaluate("e => e.scrollWidth <= e.clientWidth") and await frame.locator("#talk").evaluate("e => e.scrollWidth <= e.clientWidth")
    await frame.get_by_role("button", name="Close").click()
    await expect(page.get_by_role("button", name="Field help", exact=True)).to_be_visible()


@pytest.mark.parametrize("theme, scheme, dark", [("device", "dark", True), ("device", "light", False), ("light", "dark", False), ("dark", "light", True)])
async def test_light_and_dark(web, theme, scheme, dark):
    await anyone(web, theme=theme, color="#ffcc00", corner="left")
    page = await web.visit(color_scheme=scheme)
    frame = await web.chat(page)
    await expect(frame.get_by_label("Your question")).to_be_visible()
    shown = await frame.locator("body").evaluate("e => getComputedStyle(e).backgroundColor")
    assert (sum(map(int, re.findall(r"\d+", shown)[:3])) < 200) is dark
    send = frame.get_by_role("button", name="Send")
    assert await send.evaluate("e => [getComputedStyle(e).backgroundColor, getComputedStyle(e).color]") == ["rgb(255, 204, 0)", "rgb(11, 11, 11)"]
    assert (await page.locator("iframe").bounding_box())["x"] == 24
