"""Signing in to a chat in a small window."""
import html
import re

import pytest

from src.sso import store as sso
from tests.test_sso.standin import ADDRESS

pytestmark = pytest.mark.asyncio


async def come_back(desk, client, slug="field-help", **changes):
    """To the service and back, as the small window does it."""
    there = await client.get(f"{slug}/sign-in")
    while there.headers["location"].startswith("https://chat.example.org"):
        there = await client.get(there.headers["location"])
    assert there.status_code == 303 and there.headers["location"].startswith(ADDRESS)
    return await client.get("signed-in", params={**desk.ready.there.sign_in(there.headers["location"]), **changes})


def code_in(page):
    return re.search(r'data-code="([A-Za-z0-9_-]{43})"', page.text)[1]


async def exchange(client, code, slug="field-help", **headers):
    return await client.post(f"{slug}/session", data={"code": code}, headers=headers)


async def test_the_whole_way(desk):
    await desk.widget()
    window, chat = desk.browser(), desk.browser()
    page = await come_back(desk, window)
    assert page.status_code == 200 and 'data-slug="field-help"' in page.text and "static/window.js" in page.text
    assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
    cookie = next(c for c in window.cookies.jar)
    assert cookie.name == "sauron_widgets_sign_in" and cookie.path == "/sauron/widgets" and cookie.secure
    came = await exchange(chat, code_in(page))
    assert came.status_code == 200 and came.json()["name"] == "dana@example.org" and not chat.cookies
    headers = {"X-Sauron-Chat": came.json()["session"]}
    assert (await chat.get("field-help/me", headers=headers)).json() == {"name": "dana@example.org", "until": came.json()["until"]}
    assert (await exchange(chat, code_in(page))).status_code == 401, "It works once"
    assert (await chat.post("field-help/sign-out", headers=headers)).status_code == 200
    assert (await chat.get("field-help/me", headers=headers)).status_code == 401


async def test_the_code_is_never_in_an_address(desk):
    await desk.widget()
    page = await come_back(desk, desk.browser())
    assert code_in(page) not in str(page.url) and code_in(page) not in str(page.headers)


async def test_other_sites_get_nothing(desk):
    await desk.widget()
    page = await come_back(desk, desk.browser())
    for origin in ("https://evil.example", "https://portal.example.org", "null", ""):
        assert (await exchange(desk.browser(), code_in(page), Origin=origin)).status_code == 403
        assert (await desk.client.post("field-help/sign-out", headers={"Origin": origin})).status_code == 403
    assert (await exchange(desk.browser(), code_in(page))).status_code == 200


async def test_another_browser_cant_finish_it(desk):
    await desk.widget()
    first = await desk.browser().get("field-help/sign-in")
    first = await desk.browser().get(first.headers["location"]) if "chat.example.org" in first.headers["location"] else first
    came = await desk.browser().get("signed-in", params=desk.ready.there.sign_in(first.headers["location"]))
    assert came.status_code == 400 and "another browser" in came.text and "data-code" not in came.text


async def test_several_services_can_be_chosen(desk):
    await desk.widget()
    service = await sso.service(desk.store, desk.ready.id)
    await sso.add_service(desk.store, "Partner <b>", state="on", connection=service.connection)
    page = await desk.client.get("field-help/sign-in")
    assert page.status_code == 200 and "Sign in with Keycloak" in page.text and "Partner &lt;b&gt;" in page.text
    assert f"/sauron/widgets/field-help/sign-in/{desk.ready.id}" in page.text
    assert (await desk.client.get(f"field-help/sign-in/{desk.ready.id}")).headers["location"].startswith(ADDRESS)


async def test_another_account(desk):
    await desk.widget()
    there = await desk.client.get(f"field-help/sign-in/{desk.ready.id}?again=1")
    assert "prompt=login" in there.headers["location"]
    there = await desk.client.get("field-help/sign-in?again=1")
    assert there.status_code == 303 and there.headers["location"].endswith("?again=1")


async def test_what_goes_wrong_is_said_with_a_way_back(desk):
    await desk.widget()
    refused = await come_back(desk, desk.browser(), error="access_denied", code="")
    assert refused.status_code == 400 and "didn't let you in" in html.unescape(refused.text) and 'href="https://chat.example.org/sauron/widgets/field-help/sign-in"' in refused.text
    stale = await desk.client.get("signed-in", params={"state": "x", "code": "y"})
    assert stale.status_code == 400 and "Close this window" in stale.text
    desk.ready.there.down = True
    from src.sso import oidc
    getattr(oidc, "forget", lambda: None)()
    await sso.change_service(desk.store, desk.ready.id, state="off")
    assert (await desk.client.get(f"field-help/sign-in/{desk.ready.id}")).status_code == 404
    nobody = await desk.client.get("field-help/sign-in")
    assert nobody.status_code == 404 and "sign in" in nobody.text.lower()


async def test_a_widget_without_sign_in_needs_none(desk):
    await desk.widget(who="anyone", datasets=[desk.products.id], from_where="anywhere")
    assert (await desk.client.get("field-help/sign-in")).status_code == 404


async def test_somebody_without_groups_gets_in_and_is_told_why_there_is_nothing(desk):
    await desk.widget()
    desk.ready.there.person["groups"] = ["/wiki"]
    came = await exchange(desk.client, code_in(await come_back(desk, desk.browser())))
    me = await desk.client.get("field-help/me", headers={"X-Sauron-Chat": came.json()["session"]})
    assert me.status_code == 403 and me.json()["note"] == "Groups at Keycloak: /wiki" and me.json()["name"] == "dana@example.org"
