"""Signing in to "My documents" with a company account, without a link from Open WebUI."""
import re
import time

import pytest
import pytest_asyncio

from src.config import settings
from src.documents_page import links
from src.sso import store as sso
from tests.test_documents_page.test_routes import HOME, OWNER, SITE, desk  # noqa: F401
from tests.test_sso.conftest import ready  # noqa: F401
from tests.test_sso.standin import ADDRESS

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def page(desk, ready, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "figure_public_base_url", SITE + "/sauron")
    monkeypatch.setattr(settings, "figure_link_signing_secret", "a-made-up-secret-for-tests-of-the-page")
    monkeypatch.setattr(settings, "control_panel_address", "")  # isn't needed here
    ready.there.person["groups"] = ["/network", "/network-owners"]
    await desk.store.add_acl_group("network-owners")
    group = await sso.add_company_group(desk.store, ready.id, "/network-owners")
    await sso.map_group(desk.store, group.id, gives=["network-owners"])
    ready.desk, ready.client = desk, desk.browser()

    async def come_back(response, **changes):
        assert response.status_code in (302, 303, 307) and response.headers["location"].startswith(ADDRESS), response.headers.get("location")
        return await ready.client.get(HOME + "/signed-in", params={**ready.there.sign_in(response.headers["location"]), **changes})
    ready.come_back = come_back
    return ready


async def test_the_way_in(page):
    await page.desk.file()
    first = await page.client.get("")
    assert first.status_code == 401 and "Sign in with Keycloak" in first.text and "my documents" in first.text and "Open WebUI" in first.text
    way = re.search(r'href="([^"]*/sign-in/\d+)"', first.text)[1]
    assert way == f"{HOME}/sign-in/{page.id}"
    came = await page.come_back(await page.client.get(way))
    assert came.status_code == 303 and came.headers["location"] == HOME + "/"
    cookie = next(c for c in came.headers.get_list("set-cookie") if c.startswith("sauron_my_documents="))
    for part in ("HttpOnly", "Secure", "SameSite=lax", "Path=/sauron/my-documents", "Max-Age=3600"):
        assert part in cookie, cookie
    assert "Upload files" in (await page.client.get("")).text
    me = (await page.client.get("api/me")).json()
    assert (me["name"], me["service"], [d["name"] for d in me["datasets"]]) == ("dana@example.org", "Keycloak", ["Network guides"])
    assert 3500 < me["seconds"] <= 3600
    assert (await page.client.post("api/files/guide/delete")).status_code == 200
    assert [(a.who, a.action) for a in await page.store.list_activity()] == [("dana@example.org", "deleted")]


async def test_a_link_from_open_webui_works_as_before(page):
    url = await links.new_link(page.store, "ana", OWNER)
    assert (await page.client.post(url)).status_code == 303
    me = (await page.client.get("api/me")).json()
    assert (me["name"], me["service"]) == ("ana", "")
    # and it can follow a sign-in in the same browser
    await page.come_back(await page.client.get(f"sign-in/{page.id}"))
    assert (await page.client.get("api/me")).json()["name"] == "dana@example.org"
    assert (await page.client.post(await links.new_link(page.store, "ana", OWNER))).status_code == 303
    assert (await page.client.get("api/me")).json()["name"] == "ana"


async def test_without_a_service_only_open_webui_is_named(page):
    await sso.change_service(page.store, page.id, state="off")
    first = await page.client.get("")
    assert first.status_code == 401 and "Open this page from Open WebUI" in first.text and "Sign in" not in first.text
    assert (await page.client.get(f"sign-in/{page.id}")).status_code == 404


async def test_after_an_hour_the_page_goes_past_the_service(page):
    await page.come_back(await page.client.get(f"sign-in/{page.id}"))
    await sso.end_signed_in(page.store, service_id=page.id)
    assert (await page.client.get("api/me")).status_code == 401
    again = await page.client.get("")
    assert again.status_code == 303 and again.headers["location"] == f"{HOME}/sign-in/{page.id}"
    assert (await page.come_back(await page.client.get(again.headers["location"]))).status_code == 303


async def test_signing_out(page):
    await page.come_back(await page.client.get(f"sign-in/{page.id}"))
    assert (await page.client.post("sign-out", headers={"Origin": "https://evil.example"})).status_code == 403
    assert (await page.client.get("api/me")).status_code == 200
    assert (await page.client.post("sign-out")).status_code == 200
    assert (await page.client.get("api/me")).status_code == 401
    first = await page.client.get("")
    assert first.status_code == 401 and "Sign in with Keycloak" in first.text


async def test_without_rights(page):
    page.there.person["groups"] = ["/wiki", "<b>/x</b>"]
    came = await page.come_back(await page.client.get(f"sign-in/{page.id}"))
    assert came.status_code == 403 and "dana@example.org" in came.text and "/wiki" in came.text and "<b>/x" not in came.text
    assert not [c for c in came.headers.get_list("set-cookie") if c.startswith("sauron_my_documents=") and "Max-Age=0" not in c]
    first = await page.client.get("")
    assert first.status_code == 401 and "Sign in with Keycloak" in first.text


async def test_who_manages_nothing_gets_in_and_is_told_so(page):
    page.there.person["groups"] = ["/network"]
    assert (await page.come_back(await page.client.get(f"sign-in/{page.id}"))).status_code == 303
    assert (await page.client.get("api/me")).json()["datasets"] == []


async def test_taken_rights_count_at_once(page):
    await page.come_back(await page.client.get(f"sign-in/{page.id}"))
    group = next(g for g in await sso.company_groups(page.store) if g.value == "/network-owners")
    await sso.map_group(page.store, group.id, gives=[])
    assert (await page.client.get("api/me")).json()["datasets"] == []


async def test_problems(page, monkeypatch):
    came = await page.come_back(await page.client.get(f"sign-in/{page.id}"), error="access_denied", error_description="<script>x</script>")
    assert came.status_code == 400 and "let you in" in came.text and "<script>x" not in came.text and "Sign in again" in came.text
    assert (await page.client.get("signed-in")).status_code == 400
    page.there.down = True
    monkeypatch.setattr("src.sso.oidc.time.monotonic", lambda now=time.monotonic(): now + 61)
    down = await page.client.get(f"sign-in/{page.id}")
    assert down.status_code == 503 and "can&#x27;t be reached" in down.text


async def test_a_session_of_the_control_panel_is_none_here(page):
    from src.sso import sessions
    token = await sessions.start(page.store, sessions.PANEL, name="dana", service_id=page.id, subject="p", company_groups=["/network"], seconds=60)
    page.client.cookies.set("sauron_my_documents", token, domain="chat.example.com", path="/sauron/my-documents")
    assert (await page.client.get("api/me")).status_code == 401


async def test_nothing_is_there_while_the_page_is_off(page, monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    for method, path in (("GET", f"sign-in/{page.id}"), ("GET", "signed-in"), ("POST", "sign-out")):
        assert (await page.client.request(method, path)).status_code == 404
