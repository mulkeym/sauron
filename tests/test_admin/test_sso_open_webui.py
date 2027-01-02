"""Settings → Single sign-on: switching Open WebUI over to the person's own sign-in."""
import re

import pytest

from src.config import settings
from src.sso import store as sso
from src.sso.oidc import Connection
from tests.test_admin.test_dataset_page import words
from tests.test_admin.test_sign_in import panel  # noqa: F401
from tests.test_admin.test_sso_page import switched_on
from tests.test_admin.test_sso_wizard import API, FORM, PAGE, desk  # noqa: F401
from tests.test_sso.conftest import ready, store  # noqa: F401

pytestmark = pytest.mark.asyncio


async def section(desk) -> str:  # noqa: F811
    page = await desk.page()
    return page.split('id="open-webui"')[1].split("</section>")[0] if 'id="open-webui"' in page else ""


async def require(desk, on="true"):  # noqa: F811
    return await desk.post("/own-sign-in", {"on": on})


def closed(html) -> bool:
    return "disabled" in re.search(r"<button[^>]*>Require the person(&#39;|')s own sign-in", html)[0]


async def test_only_with_a_service(desk):  # noqa: F811
    assert await section(desk) == ""
    await switched_on(desk)
    text = words(await section(desk))
    assert "Groups not checked" in text and "OAuth" in text and "Nobody has asked" in text


async def test_who_comes_with_their_own_sign_in(desk):  # noqa: F811
    service = await switched_on(desk)
    await sso.saw_question(desk.store, "dana", ["open-webui"])
    await sso.saw_question(desk.store, "kim", ["open-webui"])
    await sso.saw_question(desk.store, "ines", ["open-webui"], problem="Groups at Keycloak: /wiki")
    await sso.saw_question(desk.store, "lee", None)
    await sso.saw_question(desk.store, "sam", None, [], "The sign-in has expired. <b>", service_id=service.id)
    html = await section(desk)
    text = words(html)
    assert "3 of 5 people came with their own sign-in" in text
    rows = {row.split("</td>")[0].rpartition(">")[2]: words(row) for row in html.split("<tr data-find=")[1:]}
    assert set(rows) == {"ines", "lee", "sam"}
    assert "/wiki" in rows["ines"] and "without" in rows["lee"] and "expired" in rows["sam"] and "<b>." not in html and "&lt;b&gt;" in html


async def test_it_can_be_required_once_somebody_came_with_it(desk):  # noqa: F811
    await switched_on(desk)
    await sso.saw_question(desk.store, "lee", None)
    assert closed(await section(desk))
    refused = await require(desk)
    assert refused.status_code == 422 and "Nobody has come with their own sign-in yet" in words(refused.text)
    assert settings.require_own_sign_in is False
    await sso.saw_question(desk.store, "dana", ["open-webui"])
    html = await section(desk)
    assert not closed(html) and re.search(r'data-sure="[^"]*1 person[^"]*lee', html)
    assert (await require(desk)).headers["location"] == f"{PAGE}#open-webui"
    assert settings.require_own_sign_in is True
    text = words(await section(desk))
    assert "Own sign-in required" in text and "Groups not checked" not in text and "lee" in text
    assert any("own sign-in" in e.what and "on" in e.what for e in await sso.events(desk.store))


async def test_and_taken_back(desk):  # noqa: F811
    await switched_on(desk)
    await sso.saw_question(desk.store, "dana", ["open-webui"])
    await require(desk)
    assert (await require(desk, "false")).status_code == 303
    assert settings.require_own_sign_in is False and "Groups not checked" in words(await section(desk))


async def test_all_settings_keeps_to_the_same_rule(desk):  # noqa: F811
    await switched_on(desk)
    form = {"require_own_sign_in": "true"}
    reply = await desk.client.post("/admin/api/settings", data=form)
    assert reply.status_code == 422 and "Nobody has come" in words(reply.text) and settings.require_own_sign_in is False
    await sso.saw_question(desk.store, "dana", ["open-webui"])
    assert (await desk.client.post("/admin/api/settings", data=form)).status_code == 200 and settings.require_own_sign_in is True


async def test_links_that_name_groups_from_open_webui_end_with_the_switch(desk):  # noqa: F811
    from src.documents_page import links
    await switched_on(desk)
    await sso.saw_question(desk.store, "dana", ["open-webui"])
    session = await links.redeem(desk.store, (await links.new_link(desk.store, "dana", ["network"])).rpartition("/")[2])
    assert await links.person(desk.store, session)
    await require(desk)
    assert await links.person(desk.store, session) is None


async def test_a_program_has_to_be_accepted(desk):  # noqa: F811
    service = await switched_on(desk)
    await sso.saw_question(desk.store, "dana", None, ["open-webui"], "This sign-in was made for open-webui.", service_id=service.id)
    html = await section(desk)
    assert "open-webui" in html and f'action="{API}/{service.id}/programs"' in html and "made for open-webui, which isn't accepted yet" in words(html).replace("&#39;", "'")
    assert (await desk.post(f"/{service.id}/programs", {"add": "open-webui"})).headers["location"] == f"{PAGE}#open-webui"
    assert (await desk.service()).connection.programs == ("open-webui",)
    html = await section(desk)
    assert 'name="add"' not in html and 'name="remove" value="open-webui"' in html
    assert "before open-webui was accepted" in words(html)
    assert any("open-webui" in e.what for e in await sso.events(desk.store))
    await desk.post(f"/{service.id}/programs", {"remove": "open-webui"})
    assert (await desk.service()).connection.programs == ()


async def test_only_programs_that_came_can_be_accepted(desk):  # noqa: F811
    service = await switched_on(desk)
    for name in ("", "never-seen"):
        await desk.post(f"/{service.id}/programs", {"add": name})
    assert (await desk.service()).connection.programs == ()


async def test_accepted_programs_stay_when_the_service_is_changed(desk):  # noqa: F811
    service = await switched_on(desk)
    await desk.post(f"/{service.id}/connect", {**FORM, "scopes": "openid groups", "secret": ""})
    await sso.saw_question(desk.store, "dana", None, ["open-webui"], "made for", service_id=service.id)
    await desk.post(f"/{service.id}/programs", {"add": "open-webui"})
    now = await desk.service()
    assert now.connection.programs == now.draft.programs == ("open-webui",) and now.draft.scopes == "openid groups"
    await desk.post(f"/{service.id}/discard")
    assert (await desk.service()).connection.programs == ("open-webui",)


async def test_microsoft_needs_a_token_made_for_sauron(desk):  # noqa: F811
    service = await switched_on(desk)
    assert "MICROSOFT_OAUTH_SCOPE" not in await section(desk)
    await sso.change_service(desk.store, service.id, connection=Connection("https://login.microsoftonline.com/made-up/v2.0", "sauron-id", field="groups"))
    html = await section(desk)
    assert "MICROSOFT_OAUTH_SCOPE=openid email profile offline_access api://sauron-id/" in html and "requestedAccessTokenVersion" in html


async def test_switching_the_service_off_says_what_it_does_to_questions(desk):  # noqa: F811
    service = await switched_on(desk)
    await sso.saw_question(desk.store, "dana", ["open-webui"])
    assert "ask" not in re.search(r'data-sure="(Switch off[^"]*)"', await desk.page())[1]
    await require(desk)
    assert "nobody can ask" in re.search(r'data-sure="(Switch off[^"]*)"', await desk.page())[1]
    await desk.post(f"/{service.id}/off")
    text = words(await section(desk))
    assert "No sign-in service is switched on, so every question is refused" in text and "Use the names from Open WebUI again" in text


async def test_a_long_list_can_be_searched(desk):  # noqa: F811
    await switched_on(desk)
    for number in range(12):
        await sso.saw_question(desk.store, f"person-{number}", None)
    html = await section(desk)
    assert all(f"person-{n}<" in html for n in range(12)) and "data-filter" in html


async def test_somebody_has_to_have_access(desk):  # noqa: F811
    await switched_on(desk)
    await sso.saw_question(desk.store, "ines", ["open-webui"], problem="Groups at Keycloak: /wiki")
    assert closed(await section(desk)) and "Map their groups first" in words((await require(desk)).text)
