"""What can be reached under /widgets, by whom."""
import asyncio
import html
import json

import pytest

from src.config import settings
from src.sso import store as sso
from src.widgets import address, pages, routes
from tests.test_widgets.conftest import PAGE, data_of

pytestmark = pytest.mark.asyncio


async def ask(desk, slug="field-help", headers=None, client=None, **form):
    return await (client or desk.client).post(f"{slug}/ask", data={"question": "Which port?", **form}, headers=headers or {})


def events(response):
    return [json.loads(line[6:]) for line in response.text.split("\n\n") if line.startswith("data: ")]


# The page and its files

async def test_the_page_of_a_chat(desk):
    await desk.widget(title='Help <for> "you"', greeting="Hello", questions="One?\nTwo?", sites="https://portal.example.org\nhttps://*.sites.example.org")
    page = await desk.client.get("field-help")
    assert page.status_code == 200 and "<for>" not in page.text
    policy = page.headers["content-security-policy"]
    assert "frame-ancestors https://portal.example.org https://*.sites.example.org" in policy and "unsafe" not in policy and "x-frame-options" not in page.headers
    widget = data_of(page.text)
    assert widget == {"slug": "field-help", "title": 'Help <for> "you"', "greeting": "Hello", "questions": ["One?", "Two?"], "signed": True, "color": "#0b6477", "on_color": "#ffffff",
                      "theme": "device", "days": settings.question_history_days, "longest": 4000}
    assert 'src="/sauron/widgets/static/page.js?v=' in page.text


async def test_files_for_browsers(desk):
    for name in pages.FILES:
        came = await desk.client.get(f"static/{name}")
        assert came.status_code == 200 and came.headers["x-content-type-options"] == "nosniff", name
    script = await desk.client.get("chat.js")
    assert script.status_code == 200 and "javascript" in script.headers["content-type"] and script.headers["cross-origin-resource-policy"] == "cross-origin"
    for name in ("page.html", "../store.py", "%2e%2e/store.py", "nothing.js"):
        assert (await desk.client.get(f"static/{name}")).status_code == 404


@pytest.mark.parametrize("state", ["off", "deleted", "unknown"])
async def test_a_widget_that_isnt_there_looks_the_same(desk, state):
    widget = await desk.widget()
    if state == "off":
        await desk.widgets.switch(desk.store, "ana", widget.id, False)
    elif state == "deleted":
        await desk.widgets.remove(desk.store, "ana", widget.id)
    slug, headers = "other" if state == "unknown" else widget.slug, await desk.session()
    page = await desk.client.get(slug)
    assert page.status_code == 404 and "This chat isn't available" in html.unescape(page.text) and "Field" not in page.text and "portal" not in str(page.headers)
    assert "x-frame-options" not in page.headers, "The website's visitors should see the message and not an error of the browser"
    for response in (await desk.client.get(f"{slug}/look"), await desk.client.get(f"{slug}/me", headers=headers), await ask(desk, slug, headers), await desk.client.get(f"{slug}/sign-in")):
        assert response.status_code == 404, response.request.url
        assert "Field" not in response.text
    assert (await ask(desk, slug, headers)).json()["kind"] == "gone" and not desk.query.calls


async def test_without_an_address_there_is_nothing(desk, monkeypatch):
    await desk.widget()
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    for path in ("field-help", "field-help/look", "chat.js", "static/page.css"):
        assert (await desk.client.get(path)).status_code == 404, path


async def test_the_rest_of_sauron_stays_closed(desk):
    client = desk.browser()
    client.base_url = "https://chat.example.org/sauron/"
    for path in ("widgetsx", "widget", "api/documents", "admin/api/settings"):
        assert (await client.get(path)).status_code in (401, 403), path
    assert (await client.get("widgets")).status_code == 404 and (await client.get("widgets/")).status_code == 404


async def test_every_answer_is_private(desk):
    await desk.widget()
    for path in ("field-help/me", "nothing/here", "static/page.js", "field-help/look"):
        headers = (await desk.client.get(path)).headers
        assert headers["cache-control"] in ("no-store", "no-cache") and headers["x-content-type-options"] == "nosniff", path
        assert "set-cookie" not in headers


# What the script of a website is told

async def test_the_look(desk):
    await desk.widget(title="Help", color="#ffcc00", picture="eye", corner="left", theme="dark")
    came = await desk.client.get("field-help/look", headers={"Origin": "https://portal.example.org"})
    assert came.json() == {"title": "Help", "color": "#ffcc00", "on_color": "#0b0b0b", "picture": "eye", "corner": "left", "theme": "dark"}
    assert came.headers["access-control-allow-origin"] == "*"


async def test_the_look_with_a_picture_of_your_own(desk, monkeypatch, tmp_path):
    from PIL import Image

    from src import branding
    monkeypatch.setattr(branding, "PLACE", tmp_path / "picture.png")
    await desk.widget(picture="eye")
    branding.keep(Image.new("RGBA", (30, 30), "navy"))
    try:
        image = (await desk.client.get("field-help/look")).json()["image"]
        assert image == f"brand.png?v={branding.version()}" and (await desk.client.get(f"static/{image}")).content == branding.picture()
    finally:
        branding.keep(None)
    assert "image" not in (await desk.client.get("field-help/look")).json()


# Who is asking

async def test_signed_in(desk):
    await desk.widget()
    me = (await desk.client.get("field-help/me", headers=await desk.session())).json()
    assert me["name"] == "dana@example.org" and 3500 < me["until"] - address.time.time() <= 3600


@pytest.mark.parametrize("headers", [{}, {"X-Sauron-Chat": "x" * 43}, {"Cookie": "sauron_session=abc"}])
async def test_without_a_session_nothing_is_answered(desk, headers):
    await desk.widget()
    for response in (await desk.client.get("field-help/me", headers=headers), await ask(desk, headers=headers)):
        assert response.status_code == 401 and response.json()["kind"] == "signed_out"
    assert not desk.query.calls


async def test_somebody_who_may_see_nothing_here_is_told_what_to_pass_on(desk):
    await desk.widget()
    for response in (await desk.client.get("field-help/me", headers=await desk.session("/wiki", "/admins")), await ask(desk, headers=await desk.session("/wiki", "/admins"))):
        assert response.status_code == 403 and response.json()["kind"] == "no_access"
        assert response.json()["note"] == "Groups at Keycloak: /wiki, /admins" and "Guides" not in response.text
    missing = await desk.client.get("field-help/me", headers=await desk.session(company_groups=[], state="missing"))
    assert "sent no groups" in missing.json()["note"]
    assert not desk.query.calls


async def test_a_file_with_groups_of_its_own_is_enough(desk):
    from sqlalchemy import text
    await desk.widget(datasets=[desk.secrets.id])
    headers = await desk.session()
    assert (await desk.client.get("field-help/me", headers=headers)).status_code == 403
    async with desk.store.engine.begin() as db:
        await db.execute(text("""UPDATE documents SET acl_groups = '["network"]' WHERE doc_id = 'plan'"""))
    assert (await desk.client.get("field-help/me", headers=headers)).status_code == 200


# Asking

async def test_a_question(desk):
    widget = await desk.widget()
    earlier = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello [1](#source-1)"}]
    came = await ask(desk, headers=await desk.session(), chat=json.dumps(earlier))
    assert came.status_code == 200 and came.headers["content-type"].startswith("text/event-stream") and came.headers["x-accel-buffering"] == "no"
    assert events(came)[-1]["text"] == "Port 1 is the uplink [1](#source-1)."
    call = desk.query.calls[0]
    assert (call["question"], call["user_groups"], call["dataset_ids"]) == ("Which port?", ["network", "@everyone"], widget.datasets)
    assert call["conversation"][1]["content"] == "Hello [1]"


async def test_only_its_own_page_can_ask(desk):
    await desk.widget()
    for origin in ("https://portal.example.org", "https://evil.example", "null", "", "http://chat.example.org", "https://chat.example.org.evil.example"):
        came = await ask(desk, headers={**await desk.session(), "Origin": origin})
        assert came.status_code == 403, origin
    assert not desk.query.calls


@pytest.mark.parametrize("form, status, word", [
    ({"question": "  "}, 400, "question"), ({"question": "x" * 4001}, 413, "4,001"), ({"chat": "{"}, 400, "new one"), ({"chat": json.dumps([{"role": "user", "content": "x" * 2_100_000}])}, 413, "new one")])
async def test_what_cant_be_answered_is_said_and_not_counted(desk, form, status, word):
    await desk.widget(per_person=1)
    headers = await desk.session()
    came = await ask(desk, headers=headers, **form)
    assert came.status_code == status and word in came.json()["text"]
    assert (await ask(desk, headers=headers)).status_code == 200


async def test_the_longest_question_can_be_changed(desk, monkeypatch):
    await desk.widget()
    monkeypatch.setattr(settings, "widget_longest_question", 5000)
    assert (await ask(desk, headers=await desk.session(), question="x" * 4500)).status_code == 200


async def test_the_limit_has_a_time(desk):
    await desk.widget(per_person=1)
    headers = await desk.session()
    assert (await ask(desk, headers=headers)).status_code == 200
    came = await ask(desk, headers=await desk.session())
    assert came.status_code == 429 and came.json()["kind"] == "limit" and came.json()["text"] == "You have asked 1 question in the last hour."
    assert 3500 < came.json()["again_at"] - address.time.time() <= 3600
    assert (await ask(desk, headers=await desk.session(subject="other", name="ben"))).status_code == 200


async def test_what_changes_during_a_chat_counts_at_the_next_question(desk):
    from sqlalchemy import text
    widget = await desk.widget(datasets=[desk.guides.id, desk.products.id])
    headers = await desk.session()
    assert (await ask(desk, headers=headers)).status_code == 200
    await desk.widgets.save(desk.store, "ana", widget.id, {f: getattr(widget, f) for f in desk.widgets.BLANK} | {"datasets": [desk.guides.id]})
    await ask(desk, headers=headers)
    assert desk.query.calls[-1]["dataset_ids"] == [desk.guides.id]
    async with desk.store.engine.begin() as db:
        await db.execute(text("UPDATE datasets SET active = 0 WHERE name = 'Guides'"))
    assert (await ask(desk, headers=headers)).status_code == 403
    async with desk.store.engine.begin() as db:
        await db.execute(text("UPDATE datasets SET active = 1"))
    group = next(g for g in await sso.company_groups(desk.store) if g.value == "/network")
    await sso.map_group(desk.store, group.id, gives=[])
    assert (await ask(desk, headers=headers)).status_code == 403
    await sso.map_group(desk.store, group.id, gives=["network"])
    await sso.change_service(desk.store, desk.ready.id, state="off")
    assert (await ask(desk, headers=headers)).status_code == 401
    assert len(desk.query.calls) == 2


async def test_leaving_stops_the_answer(desk):
    import socket

    import httpx
    import uvicorn
    await desk.widget()
    desk.query.go.clear()
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(desk.app, port=port, log_level="warning", lifespan="off"))
    running = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(.01)
        async with httpx.AsyncClient(headers={"Origin": "https://chat.example.org", **await desk.session()}) as client:
            async with client.stream("POST", f"http://127.0.0.1:{port}/widgets/field-help/ask", data={"question": "q"}) as came:
                text = came.aiter_text()  # kept, because its end would end the request
                assert "Reading your question" in await anext(text)
                await asyncio.sleep(.05)
                assert desk.query.calls and not desk.query.cancelled
        for _ in range(100):
            if desk.query.cancelled:
                break
            await asyncio.sleep(.02)
        assert desk.query.cancelled
    finally:
        server.should_exit = True
        await running


# The button "Check" of the control panel

async def test_only_the_control_panel_learns_what_sauron_sees(desk, monkeypatch):
    for key in ("", "x", "x" * 32):
        assert (await desk.client.get("check", params={"key": key})).status_code == 404
    key = address.new_check()
    came = await desk.client.get("check", params={"key": key}, headers={"Origin": "http://panel.example.org"})
    assert came.json() == {"sauron": True, "you": "192.0.2.50", "proxy": "", "believes_all": False} and came.headers["access-control-allow-origin"] == "*"
    behind = {"X-Forwarded-For": "203.0.113.9"}
    assert (await desk.client.get("check", params={"key": key}, headers=behind)).json() == {"sauron": True, "you": "192.0.2.50", "proxy": "192.0.2.50", "believes_all": False}
    already = {"X-Forwarded-For": "192.0.2.50"}  # Uvicorn has put the visitor in the place of a proxy on this computer
    assert (await desk.client.get("check", params={"key": key}, headers=already)).json() == {"sauron": True, "you": "192.0.2.50", "proxy": "", "believes_all": False}
    monkeypatch.setattr(settings, "trusted_proxies", "192.0.2.0/24")
    assert (await desk.client.get("check", params={"key": key}, headers=behind)).json() == {"sauron": True, "you": "203.0.113.9", "proxy": "", "believes_all": False}


async def test_security_filters_let_every_request_through(desk):
    """Filters in front of websites commonly allow only GET and POST, and a body only as a form."""
    from tests.test_documents_page.test_routes import all_routes
    found = dict([*all_routes(routes.checking), *all_routes(routes.router)])
    assert {m for methods in found.values() for m in methods} <= {"GET", "HEAD", "POST"}
    # A new one needs a look at who may use it.
    assert set(found) == {"/widgets" + path for path in ("/chat.js", "/static/{name}", "/check", "/signed-in", "/{slug}", "/{slug}/look", "/{slug}/me", "/{slug}/ask", "/{slug}/picture", "/{slug}/session",
                                                         "/{slug}/sign-in", "/{slug}/sign-in/{service_id}", "/{slug}/sign-out")}
    assert PAGE.endswith(address.PATH)
