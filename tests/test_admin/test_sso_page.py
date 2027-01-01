"""Settings → Single sign-on: the services, sessions and the emergency account."""
import re

import pytest

from src.config import settings
from src.sso import sessions, sign_in, store as sso
from src.sso.oidc import Connection, Problem
from tests.test_admin.test_dataset_page import words
from tests.test_admin.test_sign_in import panel  # noqa: F401
from tests.test_admin.test_sso_wizard import API, FORM, PAGE, desk  # noqa: F401
from tests.test_sso.conftest import ready, store  # noqa: F401
from tests.test_sso.standin import ADDRESS

pytestmark = pytest.mark.asyncio


async def switched_on(desk, name="Keycloak"):  # noqa: F811
    service = await desk.connect(name=name)
    await desk.try_it()
    await desk.post(f"/{service.id}/switch", {"panel": [(await desk.group("/admins")).id]})
    return service


async def as_dana(desk, service):  # noqa: F811
    await desk.come_back(await desk.client.get(f"/admin/sign-in/{service.id}"))


async def test_before_there_is_a_service(desk):  # noqa: F811
    page = await desk.page()
    text = words(page)
    assert "Set it up" in text and f'href="{PAGE}/new"' in page and "Off" in text
    assert "Check a person again after" in text and "Emergency account" in text


async def test_services_and_their_state(desk):  # noqa: F811
    service = await switched_on(desk)
    await desk.post(f"/groups/{(await desk.group('/network')).id}", {"add": "network"})
    other = await desk.post("/connect", {**FORM, "name": "PingFederate", "go": "next"})
    assert other.status_code == 303
    text = words(await desk.page(f"?on={service.id}"))
    assert "Keycloak" in text and "login.example.org" in text and "2 of 3" in text and "Being set up" in text and "Only tried" not in text
    assert "Signing in with Keycloak is switched on" in text
    await as_dana(desk, service)
    page = await desk.page()
    assert "<time" in page.split("login.example.org")[1].split("</tr>")[0]
    await desk.post(f"/{service.id}/connect", {**FORM, "scopes": "openid groups", "secret": ""})
    assert "A change waits" in words(await desk.page())
    await desk.post(f"/{service.id}/discard")
    assert "A change waits" not in words(await desk.page()) and (await sso.service(desk.store, service.id)).draft is None


async def test_the_last_problem_is_shown(desk):  # noqa: F811
    service = await switched_on(desk)
    async with desk.browser() as other:
        await other.get("/admin/signed-in", params={"state": "x"})
        way = await other.get(f"/admin/sign-in/{service.id}")
        state = re.search(r"state=([^&]+)", way.headers["location"])[1]
        await other.get("/admin/signed-in", params={"state": state, "error": "access_denied", "error_description": "<b>no</b>"})
    page = await desk.page()
    assert "didn't let you in" in words(page).replace("&#39;", "'") and "<b>no" not in page


async def test_switching_off_and_removing(desk):  # noqa: F811
    service = await switched_on(desk)
    token = await sessions.start(desk.store, "documents", name="lee", service_id=service.id, subject="p-2", company_groups=["/admins"], seconds=60)
    assert (await desk.post(f"/{service.id}/off")).headers["location"] == PAGE
    assert (await sso.service(desk.store, service.id)).state == "off" and await sessions.person(desk.store, "documents", token) is None
    page = await desk.page()
    assert f'href="{PAGE}/{service.id}/switch"' in page
    await desk.post(f"/{service.id}/remove")
    assert not await sso.services(desk.store) and not await sso.company_groups(desk.store)
    said = [e.what for e in await sso.events(desk.store) if e.kind == "change"]
    assert "Switched off signing in with Keycloak" in said and "Removed the sign-in service Keycloak with its groups" in said
    assert (await desk.post(f"/{service.id}/off")).headers["location"] == PAGE  # already gone


async def test_ended_sessions_dont_come_back_with_the_service(desk):  # noqa: F811
    service = await switched_on(desk)
    token = await sessions.start(desk.store, "panel", name="lee", service_id=service.id, subject="p-2", company_groups=["/admins"], seconds=600)
    await desk.post(f"/{service.id}/off")
    await sso.change_service(desk.store, service.id, state="on")
    assert await sessions.person(desk.store, "panel", token) is None


async def test_nobody_is_locked_out(desk, monkeypatch):  # noqa: F811
    service = await switched_on(desk)
    await as_dana(desk, service)
    save = {"emergency_account": "false", "session_minutes": "60", "wrong_passwords": "5", "access_log_days": "365"}
    assert (await desk.post("/settings", save)).headers["location"] == f"{PAGE}?saved=1" and settings.emergency_account is False
    for path in ("off", "remove"):
        refused = await desk.post(f"/{service.id}/{path}")
        assert refused.status_code == 422 and "nobody could" in words(refused.text), path
    assert (await sso.service(desk.store, service.id)).state == "on"
    assert (await desk.post("/settings", {**save, "emergency_account": "true"})).status_code == 303 and settings.emergency_account
    assert (await desk.post(f"/{service.id}/off")).status_code == 303


async def test_the_emergency_account_cant_switch_itself_off(desk):  # noqa: F811
    await switched_on(desk)
    refused = await desk.post("/settings", {"emergency_account": "false"})
    assert refused.status_code == 422 and "company account first" in words(refused.text) and settings.emergency_account


async def test_settings(desk):  # noqa: F811
    saved = await desk.post("/settings", {"session_minutes": "30", "wrong_passwords": "3", "access_log_days": "0", "emergency_account": "true"})
    assert saved.status_code == 303 and (settings.session_minutes, settings.wrong_passwords, settings.access_log_days) == (30, 3, 0)
    for wrong in ({"session_minutes": "2"}, {"session_minutes": "soon"}, {"wrong_passwords": "0"}, {"access_log_days": "-1"}):
        refused = await desk.post("/settings", wrong)
        name = next(iter(wrong))
        assert refused.status_code == 422 and re.search(rf'id="{name}"[^>]*aria-invalid="true"', refused.text), wrong
    assert settings.session_minutes == 30


async def test_another_password(desk):  # noqa: F811
    page = await desk.page()
    assert "right horse" not in page and 'id="emergency"' in page
    good = "a longer made-up one"
    for form, said in (({"password": good, "again": good + "x"}, "aren't the same"), ({"password": "tiny one", "again": "tiny one"}, "12"),
                       ({"password": "password123", "again": "password123"}, "12"), ({"password": "", "again": ""}, "12")):
        refused = await desk.post("/password", {"username": "admin", **form})
        assert refused.status_code == 422 and said in words(refused.text).replace("&#39;", "'"), form
        assert not form["password"] or form["password"] not in refused.text
    saved = await desk.post("/password", {"username": "keeper", "password": good, "again": good})
    assert saved.status_code == 303 and (settings.admin_username, settings.admin_password) == ("keeper", good)
    said = [e.what for e in await sso.events(desk.store) if e.kind == "change"]
    assert "Changed the password of the emergency account" in said and not any(good in what for what in said)
    async with desk.browser() as other:
        assert (await other.post("/admin/emergency", data={"username": "keeper", "password": good})).status_code == 302


async def test_the_old_places_lead_here(desk, monkeypatch):  # noqa: F811
    security = await desk.client.get("/admin/settings/security")
    assert 'name="admin_password"' not in security.text and PAGE in security.text
    monkeypatch.setattr(settings, "admin_password", "password123")
    assert f"{PAGE}#emergency" in (await desk.client.get("/admin/")).text


async def test_trouble_is_kept_with_its_time(desk):  # noqa: F811
    service = await sso.add_service(desk.store, "Keycloak", state="on", connection=Connection(ADDRESS, "sauron"))
    sign_in._trouble(service, Problem("Made-up trouble.", "Do this."))
    text = words(await desk.page())
    assert "Made-up trouble. Do this." in text


async def test_a_service_from_variables_comes_back_so_it_cant_be_removed(desk, monkeypatch):  # noqa: F811
    from src.sso import environment
    service = await switched_on(desk)
    await sso.change_service(desk.store, service.id, environment={"name": "Keycloak"}, state="off")
    monkeypatch.setenv("SSO_ADDRESS", ADDRESS)
    environment.forget()
    page = await desk.page()
    assert "Set up by variables" in words(page) and f'action="{API}/{service.id}/remove"' not in page
    reply = await desk.post(f"/{service.id}/remove")
    assert reply.status_code == 422 and "SSO_ADDRESS" in words(reply.text) and await sso.service(desk.store, service.id)
    monkeypatch.delenv("SSO_ADDRESS")
    environment.forget()
    assert f'action="{API}/{service.id}/remove"' in await desk.page()
    await desk.post(f"/{service.id}/remove")
    assert await sso.service(desk.store, service.id) is None


async def test_a_refusal_stays_in_its_place_in_the_menu(desk):  # noqa: F811
    service = await desk.connect()
    await desk.try_it()
    refused = await desk.post(f"/{service.id}/switch", {"panel": []})
    assert refused.status_code == 422
    menu = re.search(r'<nav aria-label="Pages">.*?</nav>', refused.text, re.S)[0]
    assert re.findall(r'href="([^"]+)"\s+aria-current="page"', menu) == ["/admin/settings"]
    assert '<option value="/admin/settings" selected>' in refused.text  # The menu of small windows
