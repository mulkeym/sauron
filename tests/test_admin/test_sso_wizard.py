"""Setting up single sign-on in the control panel: Connect, Try it, Map groups, Switch on."""
import json
import re

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization

from src.admin import settings_catalog as catalog
from src.config import settings
from src.sso import sign_in, store as sso
from tests.test_admin.test_dataset_page import words
from tests.test_admin.test_sign_in import HERE, panel  # noqa: F401
from tests.test_sso.conftest import ready, store  # noqa: F401
from tests.test_sso.standin import ADDRESS
from tests.test_sso.test_oidc import certificate

pytestmark = pytest.mark.asyncio
PAGE, API = "/admin/settings/sign-on", "/admin/api/sign-on"
FORM = {"address": ADDRESS, "client_id": "sauron", "secret": "made-up-secret", "name": "Keycloak", "scopes": "openid profile email", "panel_address": HERE}


@pytest_asyncio.fixture
async def desk(panel, monkeypatch, tmp_path):  # noqa: F811
    """An administrator with the emergency account, and no service yet."""
    before = settings.model_dump()
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "data/settings.json")
    await sso.remove_service(panel.store, panel.id)
    await panel.client.post("/admin/emergency", data={"username": "admin", "password": "right horse"})
    panel.client.headers["Origin"] = HERE
    sign_in.tries.clear()
    sign_in.troubles.clear()

    async def post(path, data=None, files=None, **headers):
        return await panel.client.post(API + path, data=data or {}, files=files, headers=headers)

    async def page(path=""):
        reply = await panel.client.get(PAGE + path)
        assert reply.status_code == 200, (path, reply.status_code, reply.headers.get("location"))
        return reply.text

    async def connect(**changes):
        """The first step, up to a service that is being set up."""
        reply = await post("/connect", {**FORM, "go": "next", **changes})
        assert reply.status_code == 303, words(reply.text)
        service = (await sso.services(panel.store))[-1]
        assert reply.headers["location"] == f"{PAGE}/{service.id}/try"
        panel.id = service.id
        return service

    async def try_it(field="groups"):
        there = await panel.client.get(f"{PAGE}/{panel.id}/test")
        back = await panel.come_back(there)
        assert back.status_code == 302 and back.headers["location"] == f"{PAGE}/{panel.id}/try", words(back.text)
        if field:
            assert (await post(f"/{panel.id}/field", {"field": field})).headers["location"] == f"{PAGE}/{panel.id}/map"

    async def group(value):
        return next(g for g in await sso.company_groups(panel.store, panel.id) if g.value == value)

    async def service():
        return await sso.service(panel.store, panel.id)
    panel.post, panel.page, panel.connect, panel.try_it, panel.group, panel.service = post, page, connect, try_it, group, service
    yield panel
    for name, value in before.items():
        setattr(settings, name, value)


# Connect

async def test_the_first_step_shows_what_to_register(desk):
    page = await desk.page("/new")
    text = words(page)
    assert f"{HERE}/admin/signed-in" in page and "https://chat.example.org/sauron/my-documents/signed-in" in page
    assert "https://chat.example.org/sauron/widgets/signed-in" in page
    assert all(name in text for name in ("Keycloak", "PingFederate", "Microsoft", "Any other")) and "SAML" not in text
    assert "Nothing changes for anybody until the last step" in text


async def test_check_the_connection(desk):
    came = await desk.post("/connect", FORM)
    service = (await sso.services(desk.store))[0]
    assert came.status_code == 303 and came.headers["location"] == f"{PAGE}/{service.id}/connect?checked=1"
    assert service.state == "new" and service.connection is None and service.draft.secret == "made-up-secret"
    page = await desk.page(f"/{service.id}/connect?checked=1")
    assert "The connection works" in words(page) and ADDRESS in page
    assert "/keys" in desk.there.asked


async def test_the_secret_stays_out_of_every_page(desk):
    service = await desk.connect()
    await desk.try_it()
    for path in ("", "/new", *(f"/{service.id}/{step}" for step in ("connect", "try", "map", "switch"))):
        assert "made-up-secret" not in await desk.page(path)
    # Left empty, it is kept. A tick removes it.
    await desk.post(f"/{service.id}/connect", {**FORM, "secret": ""})
    assert (await desk.service()).draft.secret == "made-up-secret"
    await desk.post(f"/{service.id}/connect", {**FORM, "secret": "", "clear_secret": "true"})
    assert (await desk.service()).draft.secret == ""


@pytest.mark.parametrize("changes, field, said", [
    ({"address": "login.example.org"}, "address", "can't be used as an address"),
    ({"address": ""}, "address", "missing"),
    ({"address": "https://nobody.example.org"}, "address", "can't be reached"),
    ({"address": ADDRESS + "/other"}, "address", "no OpenID Connect service"),
    ({"client_id": " "}, "client_id", "client ID"),
    ({"name": ""}, "name", "name"),
    ({"scopes": "profile email"}, "scopes", "openid"),
    ({"scopes": 'openid "x"'}, "scopes", "openid"),
    ({"panel_address": "sauron.example.org"}, "panel_address", "http"),
    ({"panel_address": ""}, "panel_address", "control panel"),
])
async def test_problems_are_named_beside_the_field(desk, changes, field, said):
    came = await desk.post("/connect", {**FORM, "go": "next", **changes})
    assert came.status_code == 422
    beside = re.search(rf'id="{field}-problem"[^>]*>(.*?)</p>', came.text, re.S)[1]
    assert said in words(beside).replace("&#39;", "'")
    assert re.search(rf'<input[^>]*id="{field}"[^>]*aria-invalid="true"', came.text)
    others = {**FORM, **changes}
    assert all(f'value="{others[name]}"' in came.text for name in ("client_id", "name") if name != field)
    assert "made-up-secret" not in came.text


async def test_a_failed_check_keeps_what_was_typed(desk):
    """The secret can't be shown again, so it would have to be typed again after each mistake."""
    desk.there.down = True
    failed = await desk.post("/connect", {**FORM, "go": "next"})
    assert failed.status_code == 422 and "A secret is saved" in failed.text
    service = (await sso.services(desk.store))[0]
    assert f'action="{API}/{service.id}/connect"' in failed.text
    desk.there.down = False
    again = await desk.post(f"/{service.id}/connect", {**FORM, "secret": "", "go": "next"})
    assert again.status_code == 303 and (await sso.service(desk.store, service.id)).draft.secret == "made-up-secret"
    assert len(await sso.services(desk.store)) == 1


async def test_reloading_after_a_mistake_leads_back(desk):
    for path in ("/connect", "/7/connect", "/7/switch"):
        back = await desk.client.get(API + path)
        assert back.status_code == 303 and back.headers["location"] == PAGE


def _pem(made):
    return made[0].public_bytes(serialization.Encoding.PEM)


async def test_the_certificate_of_the_organization(desk):
    root = certificate("Example Organization Root CA", authority=True)
    der = root[0].public_bytes(serialization.Encoding.DER)
    for content in (_pem(root), b"some words before\n" + _pem(root), der):
        await desk.post("/connect", FORM, files={"certificate": ("root.crt", content)})
        service = (await sso.services(desk.store))[-1]
        assert "BEGIN CERTIFICATE" in service.draft.certificate
        page = words(await desk.page(f"/{service.id}/connect"))
        assert "Example Organization Root CA" in page and "valid until" in page
        await sso.remove_service(desk.store, service.id)
    service = await desk.connect()
    await desk.post(f"/{service.id}/connect", FORM, files={"certificate": ("root.crt", _pem(root))})
    await desk.post(f"/{service.id}/connect", FORM)
    assert (await desk.service()).draft.certificate  # kept
    await desk.post(f"/{service.id}/connect", {**FORM, "clear_certificate": "true"})
    assert (await desk.service()).draft.certificate == ""


async def test_files_that_are_no_certificate(desk):
    root = certificate("Example Organization Root CA", authority=True)
    private = root[1].private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    for content, said in ((private, "private key"), (_pem(root) + private, "private key"), (b"hello", "no certificate"), (b"\x00" * 2_000_000, "no certificate")):
        came = await desk.post("/connect", FORM, files={"certificate": ("root.crt", content)})
        assert came.status_code == 422 and said in words(re.search(r'id="certificate-problem"[^>]*>(.*?)</p>', came.text, re.S)[1])
    assert all(s.draft.certificate == "" for s in await sso.services(desk.store) if s.draft)


async def test_unencrypted_addresses_are_pointed_out(desk):
    service = await desk.connect(panel_address="http://sauron.example.org:8880")
    assert settings.control_panel_address == "http://sauron.example.org:8880"
    page = words(await desk.page(f"/{service.id}/connect"))
    assert "http://sauron.example.org:8880/admin/signed-in" in page and "isn't encrypted" in page and "Microsoft" in page


async def test_the_address_of_the_control_panel_is_saved_and_recorded(desk):
    settings.control_panel_address = ""
    page = await desk.page("/new")
    assert "/admin/signed-in" not in words(page) or "data-return" in page
    await desk.connect(panel_address=HERE + "/admin/")  # The address of any of its pages will do.
    assert settings.control_panel_address == HERE
    assert json.loads(catalog.SETTINGS_PATH.read_text())["control_panel_address"] == HERE
    assert any("control_panel" in e.what or HERE in e.what for e in await sso.events(desk.store) if e.kind == "change")


async def test_my_documents_may_be_off(desk, monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    page = words(await desk.page("/new"))
    assert "my-documents/signed-in" not in page and "My documents is off" in page
    assert "widgets/signed-in" not in page and "Chat widgets have no address yet" in page


async def test_two_services_need_two_names(desk):
    await desk.connect()
    came = await desk.post("/connect", {**FORM, "name": "keycloak"})
    assert came.status_code == 422 and "already" in re.search(r'id="name-problem"[^>]*>(.*?)</p>', came.text, re.S)[1]


# Try it

async def test_the_test_shows_every_field_and_changes_nothing(desk):
    service = await desk.connect()
    before = words(await desk.page(f"/{service.id}/try"))
    assert "Sign in with Keycloak" in before and "Signed in as" not in before
    await desk.try_it(field=None)
    page = await desk.page(f"/{service.id}/try")
    text = words(page)
    assert "Signed in as dana@example.org" in text and "/wiki" in text and "Dana Reyes" in text
    assert re.search(r'<input[^>]*value="groups"[^>]*checked', page) and "suggested" in text
    assert (await desk.service()).last_sign_in_at is None and not await sso.company_groups(desk.store, service.id)
    assert (await desk.client.get("/admin/")).status_code == 200  # still signed in as before


async def test_the_chosen_field_is_kept_and_its_groups_noted(desk):
    desk.there.person |= {"department": "Field Service"}
    service = await desk.connect()
    await desk.try_it(field="department")
    assert (await desk.service()).draft.field == "department"
    assert [g.value for g in await sso.company_groups(desk.store, service.id)] == ["Field Service"]
    assert re.search(r'<input[^>]*value="department"[^>]*checked', await desk.page(f"/{service.id}/try"))
    wrong = await desk.post(f"/{service.id}/field", {"field": "no such field"})
    assert wrong.status_code == 422 and (await desk.service()).draft.field == "department"


async def test_no_groups(desk):
    desk.there.person["groups"] = None
    service = await desk.connect()
    await desk.try_it(field=None)
    text = words(await desk.page(f"/{service.id}/try"))
    assert "no groups arrived" in text and "Sign in again" in text
    assert (await desk.post(f"/{service.id}/field", {})).status_code == 422


async def test_too_many_groups(desk):
    desk.there.person |= {"groups": None, "_claim_names": {"groups": "src1"}}
    service = await desk.connect()
    await desk.try_it(field=None)
    assert "too many groups" in words(await desk.page(f"/{service.id}/try"))


async def test_a_test_that_fails_leads_back_to_the_step(desk):
    service = await desk.connect(secret="another one")
    there = await desk.client.get(f"{PAGE}/{service.id}/test")
    back = await desk.come_back(there)
    assert back.status_code == 302 and back.headers["location"] == f"{PAGE}/{service.id}/try?problem=1"
    text = words(await desk.page(f"/{service.id}/try?problem=1"))
    assert "didn't work" in text and "secret" in text
    desk.there.down = True
    from src.sso import oidc
    oidc.forget()
    down = await desk.client.get(f"{PAGE}/{service.id}/test")
    assert down.headers["location"] == f"{PAGE}/{service.id}/try?problem=1"
    assert "can't be reached" in words(await desk.page(f"/{service.id}/try?problem=1")).replace("&#39;", "'")


async def test_the_test_needs_the_address_that_people_come_back_to(desk):
    service = await desk.connect()
    async with desk.browser("http://10.0.0.5:8880") as other:
        await other.post("/admin/emergency", data={"username": "admin", "password": "right horse"})
        moved = await other.get(f"{PAGE}/{service.id}/test")
        assert moved.headers["location"] == f"{HERE}{PAGE}/{service.id}/test?moved=1"


async def test_only_administrators_test_and_change(desk):
    service = await desk.connect()
    async with desk.browser() as stranger:
        for step in ("", "/new", *(f"/{service.id}/{s}" for s in ("connect", "try", "map", "switch", "test"))):
            assert (await stranger.get(PAGE + step)).status_code in (302, 307), step
        for path in ("/connect", f"/{service.id}/connect", f"/{service.id}/field", f"/{service.id}/groups", f"/{service.id}/switch"):
            assert (await stranger.post(API + path, data=FORM)).status_code == 401, path


# Map groups

async def test_groups_get_groups(desk):
    service = await desk.connect()
    await desk.try_it()
    page = await desk.page(f"/{service.id}/map")
    text = words(page)
    assert "Use “network”, the same name" in text and "3 of 3 groups give no access yet" in text
    network, wiki = await desk.group("/network"), await desk.group("/wiki")
    path = f"/groups/{network.id}"
    plain = await desk.post(path, {"add": "network"})
    assert plain.status_code == 303 and plain.headers["location"] == f"{PAGE}/{service.id}/map#company-group-{network.id}"
    part = await desk.post(path, {"add": "field"}, **{"HX-Request": "true"})
    assert part.status_code == 200 and "<html" not in part.text and "2 of 3 groups give no access yet" in json.loads(part.headers["HX-Trigger"])["mapped"]["text"]
    assert (await desk.group("/network")).gives == ["network", "field"]
    await desk.post(path, {"drop": "network"})
    assert (await desk.group("/network")).gives == ["field"]
    said = [e.what for e in await sso.events(desk.store) if e.kind == "change"]
    assert "“/network” at Keycloak now gives field" in said
    assert (await desk.post(path, {"add": "ALL"})).status_code == 422 and (await desk.post(path, {"add": "nonsense"})).status_code == 422
    assert (await desk.post("/groups/9999", {"add": "field"})).status_code == 404
    assert (await desk.group("/wiki")).gives == [] and wiki.waiting


async def test_a_new_group_of_sauron_with_the_same_name(desk):
    """New installations have no groups to choose from."""
    desk.there.person["groups"] = ["/field-service", "CN=Network Team,OU=Groups,DC=example,DC=org", "3f2a91c4-0000-4000-8000-1b7e55d0a001", "/ALL", "/network"]
    service = await desk.connect()
    await desk.try_it()
    page = await desk.page(f"/{service.id}/map")
    assert "Create “field-service”" in page and "Create “Network Team”" in page
    assert "Create “ALL”" not in page and "Create “3f2a" not in page and "Create “network”" not in page
    group = await desk.group("/field-service")
    await desk.post(f"/groups/{group.id}", {"add": "new:field-service"})
    assert (await desk.group("/field-service")).gives == ["field-service"] and await desk.store.get_acl_group("field-service")
    assert (await desk.post(f"/groups/{group.id}", {"add": "new:something else"})).status_code == 422
    for value in ("/ALL",):
        assert (await desk.post(f"/groups/{(await desk.group(value)).id}", {"add": "new:ALL"})).status_code == 422
    assert await desk.store.get_acl_group("ALL") is None


async def test_ids_can_be_named(desk):
    desk.there.person["groups"] = ["3f2a91c4-0000-4000-8000-1b7e55d0a001", "/wiki"]
    service = await desk.connect()
    await desk.try_it()
    group = await desk.group("3f2a91c4-0000-4000-8000-1b7e55d0a001")
    page = await desk.page(f"/{service.id}/map")
    assert page.count('name="label"') == 1
    await desk.post(f"/groups/{group.id}", {"label": "Network <team>"})
    page = await desk.page(f"/{service.id}/map")
    assert "Network &lt;team&gt;" in page and "<team>" not in page and "3f2a91c4-0000-4000-8000-1b7e55d0a001" in page


async def test_a_group_can_be_typed_in(desk):
    service = await desk.connect()
    await desk.try_it()
    added = await desk.post(f"/{service.id}/groups", {"value": " /planning "})
    group = await desk.group("/planning")
    assert added.headers["location"] == f"{PAGE}/{service.id}/map#company-group-{group.id}"
    empty = await desk.post(f"/{service.id}/groups", {"value": " "})
    assert empty.status_code == 422 and "as the service sends it" in empty.text


async def test_steps_open_one_after_the_other(desk):
    service = await desk.connect()
    for step in ("map", "switch"):
        early = await desk.client.get(f"{PAGE}/{service.id}/{step}")
        assert early.status_code == 303 and early.headers["location"] == f"{PAGE}/{service.id}/try"
    await desk.try_it()
    await desk.page(f"/{service.id}/switch")
    assert (await desk.client.get(f"{PAGE}/99/map")).status_code == 303
    # Another address has to be tried again. So has another client.
    await desk.post(f"/{service.id}/connect", {**FORM, "client_id": "sauron-2"})
    assert (await desk.client.get(f"{PAGE}/{service.id}/switch")).headers["location"] == f"{PAGE}/{service.id}/try"


# Switch on

async def test_switching_on(desk):
    service = await desk.connect()
    await desk.try_it()
    network, admins = await desk.group("/network"), await desk.group("/admins")
    await desk.post(f"/groups/{network.id}", {"add": "network"})
    foreign = await sso.add_company_group(desk.store, service.id, "/planning")
    for chosen in ([], [foreign.id]):
        refused = await desk.post(f"/{service.id}/switch", {"panel": chosen})
        assert refused.status_code == 422 and "you are in yourself" in words(refused.text), chosen
        assert (await desk.service()).state == "new" and not (await desk.group("/planning")).panel
    done = await desk.post(f"/{service.id}/switch", {"panel": [admins.id, foreign.id]})
    assert done.status_code == 303 and done.headers["location"] == f"{PAGE}?on={service.id}"
    now = await desk.service()
    assert now.state == "on" and now.draft is None and now.connection.field == "groups"
    assert (await desk.group("/admins")).panel and (await desk.group("/planning")).panel and not (await desk.group("/network")).panel
    said = [e.what for e in await sso.events(desk.store) if e.kind == "change"]
    assert any("Switched on signing in with Keycloak" in what for what in said) and any("/admins" in what and "control panel" in what for what in said)
    async with desk.browser() as other:
        way = await other.get(f"/admin/sign-in/{service.id}")
        back = await other.get("/admin/signed-in", params=desk.there.sign_in(way.headers["location"]))
        assert back.status_code == 302 and (await other.get("/admin/")).status_code == 200


async def test_not_with_the_password_that_everybody_knows(desk, monkeypatch):
    service = await desk.connect()
    await desk.try_it()
    admins = await desk.group("/admins")
    monkeypatch.setattr(settings, "admin_password", "password123")
    page = words(await desk.page(f"/{service.id}/switch"))
    assert "password of its own" in page
    refused = await desk.post(f"/{service.id}/switch", {"panel": [admins.id]})
    assert refused.status_code == 422 and (await desk.service()).state == "new"
    # Without the emergency account, nobody can use that password.
    monkeypatch.setattr(settings, "admin_password", "right horse")
    await desk.post(f"/{service.id}/switch", {"panel": [admins.id]})
    await desk.come_back(await desk.client.get(f"/admin/sign-in/{service.id}"))
    monkeypatch.setattr(settings, "admin_password", "password123")
    monkeypatch.setattr(settings, "emergency_account", False)
    assert "is switched off" in words(await desk.page(f"/{service.id}/switch"))  # no test needed: signed in with this service
    assert (await desk.post(f"/{service.id}/switch", {"panel": [admins.id]})).status_code == 303


async def test_after_a_restart_the_test_is_needed_again(desk):
    service = await desk.connect()
    await desk.try_it()
    admins = await desk.group("/admins")
    sign_in.tries.clear()
    refused = await desk.post(f"/{service.id}/switch", {"panel": [admins.id]})
    assert refused.status_code == 303 and refused.headers["location"] == f"{PAGE}/{service.id}/try" and (await desk.service()).state == "new"


async def test_what_is_in_use_goes_on_during_a_change(desk):
    service = await desk.connect()
    await desk.try_it()
    admins = await desk.group("/admins")
    await desk.post(f"/{service.id}/switch", {"panel": [admins.id]})
    # A secret that is in use only goes to the service that it belongs to.
    moved = await desk.post(f"/{service.id}/connect", {**FORM, "address": "https://other.example.org", "secret": ""})
    assert moved.status_code == 422 and "Enter the secret" in re.search(r'id="secret-problem"[^>]*>(.*?)</p>', moved.text, re.S)[1]
    await desk.post(f"/{service.id}/connect", {**FORM, "scopes": "openid groups", "secret": ""})
    now = await desk.service()
    assert now.state == "on" and now.connection.scopes == "openid profile email" and now.draft.scopes == "openid groups"
    text = words(await desk.page(f"/{service.id}/connect"))
    assert "keeps working" in text
    async with desk.browser() as other:
        assert (await other.get(f"/admin/sign-in/{service.id}")).headers["location"].startswith(ADDRESS)
    await desk.try_it()
    await desk.post(f"/{service.id}/switch", {"panel": [admins.id]})
    now = await desk.service()
    assert now.draft is None and now.connection.scopes == "openid groups"


async def test_the_same_values_are_no_change(desk):
    service = await desk.connect()
    await desk.try_it()
    await desk.post(f"/{service.id}/switch", {"panel": [(await desk.group("/admins")).id]})
    await desk.post(f"/{service.id}/connect", {**FORM, "secret": "", "name": "Company account"})
    now = await desk.service()
    assert now.draft is None and now.name == "Company account"


async def test_a_service_without_a_secret(desk):
    desk.there.secret = ""
    service = await desk.connect(secret="")
    await desk.try_it()
    assert (await desk.group("/network")) and (await desk.service()).draft.secret == ""


async def test_very_many_groups_can_be_searched(desk):
    service = await desk.connect()
    await desk.try_it()
    assert "data-filter" not in await desk.page(f"/{service.id}/map")
    for number in range(30):
        await sso.add_company_group(desk.store, service.id, f"/other-{number}")
    for step in ("map", "switch"):
        page = await desk.page(f"/{service.id}/{step}")
        found = re.search(r'data-filter="([^"]+)"', page)[1]
        assert f'id="{found}"' in page and page.count('data-find="') == 33, step
