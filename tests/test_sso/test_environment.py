"""A sign-in service that is set up by variables, for automated installations."""
import json
import logging
from pathlib import Path

import pytest
import yaml
from sqlalchemy import text

from src.config import settings
from src.sso import environment, sessions, store as sso
from src.sso.oidc import Connection
from tests.test_sso.standin import ADDRESS

pytestmark = pytest.mark.asyncio
SECRET = "a-made-up-secret-from-a-variable"
ROOT = Path(__file__).parents[2]
FULL = {"SSO_ADDRESS": ADDRESS, "SSO_CLIENT_ID": "sauron", "SSO_CLIENT_SECRET": SECRET, "SSO_NAME": "Keycloak", "SSO_GROUPS_FIELD": "groups",
        "SSO_GROUPS": '{"/network": ["network"], "/field": "field"}', "SSO_PANEL_GROUPS": '["/admins"]', "SSO_PROGRAMS": '["open-webui"]', "SSO_ON": "true"}


@pytest.fixture
def start(store, monkeypatch, caplog):
    """Start Sauron with these variables."""
    caplog.set_level(logging.INFO)

    async def go(**variables):
        for name in FULL | {"SSO_SCOPES": "", "SSO_CERTIFICATE_FILE": ""}:
            monkeypatch.delenv(name, raising=False)
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        environment.forget()
        caplog.clear()
        await environment.apply(store)
        return (await sso.services(store) or [None])[0]
    yield go
    environment.forget()


async def mapped(store, service) -> dict:
    return {g.value: (g.gives, g.panel) for g in await sso.company_groups(store, service.id)}


async def test_nothing_without_variables(start, store):
    assert await start() is None and await sso.events(store) == []


async def test_made_at_the_first_start(start, store):
    service = await start(**FULL)
    assert (service.name, service.state, service.draft) == ("Keycloak", "on", None)
    assert service.connection == Connection(ADDRESS, "sauron", SECRET, field="groups", programs=("open-webui",))
    assert await mapped(store, service) == {"/network": (["network"], False), "/field": (["field"], False), "/admins": ([], True)}
    assert any("Keycloak" in e.what and e.who == "Variables" for e in await sso.events(store))
    again, events = await start(**FULL), len(await sso.events(store))
    assert again == service and len(await sso.services(store)) == 1 and events == len(await sso.events(store))


async def test_empty_variables_are_none(start, store):
    assert await start(**{name: "" for name in FULL}) is None


async def test_without_on_an_administrator_goes_on_in_the_control_panel(start):
    service = await start(SSO_ADDRESS=ADDRESS, SSO_CLIENT_ID="sauron", SSO_CLIENT_SECRET=SECRET)
    assert service.state == "new" and service.connection is None and service.draft.secret == SECRET and service.draft.field == ""
    assert (await start(**FULL)).state == "on"


async def test_the_secret_isnt_in_the_database(start, store, monkeypatch):
    service = await start(**FULL)
    await sso.change_service(store, service.id, draft=Connection(ADDRESS, "sauron", SECRET, scopes="openid groups"))
    async with store.engine.connect() as db:
        assert SECRET not in str((await db.execute(text("SELECT * FROM sign_in_services"))).all())
    assert (await sso.service(store, service.id)).draft.secret == SECRET
    assert (await start(**{**FULL, "SSO_CLIENT_SECRET": "a-newer-one"})).connection.secret == "a-newer-one"


async def test_a_secret_from_the_control_panel_wins(start, store):
    service = await start(**FULL)
    await sso.change_service(store, service.id, connection=Connection(ADDRESS, "sauron", "typed-in", field="groups"))
    assert (await start(**{**FULL, "SSO_CLIENT_SECRET": "a-newer-one"})).connection.secret == "typed-in"


async def test_changed_variables_count_unless_changed_in_the_control_panel(start, store):
    from dataclasses import replace
    service = await start(**FULL)
    await sso.change_service(store, service.id, name="Our company", connection=replace(service.connection, field="roles"))
    network = next(g for g in await sso.company_groups(store, service.id) if g.value == "/network")
    await sso.map_group(store, network.id, gives=["security"])
    now = await start(**{**FULL, "SSO_NAME": "Login", "SSO_GROUPS_FIELD": "memberOf", "SSO_CLIENT_ID": "sauron-2",
                         "SSO_GROUPS": '{"/network": ["field"], "/field": ["network"]}', "SSO_PANEL_GROUPS": '["/it"]'})
    assert now.name == "Our company" and now.connection.field == "roles"  # changed there
    assert now.connection.client_id == "sauron-2"                          # not changed there
    assert await mapped(store, now) == {"/network": (["security"], False), "/field": (["network"], False), "/admins": ([], False), "/it": ([], True)}
    later = await start(**{**FULL, "SSO_NAME": "Login", "SSO_CLIENT_ID": "sauron-2"})
    assert later.name == "Our company" and later.connection.field == "roles"


async def test_switching_off(start, store):
    service = await start(**FULL)
    token = await sessions.start(store, "panel", name="dana", service_id=service.id, subject="p-1", company_groups=["/admins"], seconds=600)
    assert await sessions.person(store, "panel", token)
    assert (await start(**{**FULL, "SSO_ON": "false"})).state == "off"
    assert (await start(**FULL)).state == "on" and await sessions.person(store, "panel", token) is None
    await sso.change_service(store, service.id, state="off")
    assert (await start(**FULL)).state == "off"  # by an administrator


async def test_the_only_way_in_stays(start, store, monkeypatch, caplog):
    await start(**FULL)
    monkeypatch.setattr(settings, "emergency_account", False)
    assert (await start(**{**FULL, "SSO_ON": "false"})).state == "on" and "only way" in caplog.text
    monkeypatch.setattr(settings, "emergency_account", True)
    assert (await start(**{**FULL, "SSO_ON": "false"})).state == "off"


async def test_a_change_of_the_service_keeps_what_an_administrator_began(start, store):
    from dataclasses import replace
    service = await start(**FULL)
    draft = replace(service.connection, scopes="openid groups")
    await sso.change_service(store, service.id, draft=draft)
    now = await start(**{**FULL, "SSO_CLIENT_ID": "sauron-2"})
    assert now.connection.client_id == "sauron-2" and now.draft == draft


async def test_missing_groups_of_sauron_are_made(start, store):
    await start(**{**FULL, "SSO_GROUPS": '{"/planning": ["planning"]}'})
    assert await store.get_acl_group("planning") is not None


async def test_the_certificate_of_the_organization(start, tmp_path, caplog):
    from cryptography.hazmat.primitives.serialization import Encoding

    from tests.test_sso.test_oidc import certificate
    pem = certificate("made-up root", authority=True)[0].public_bytes(Encoding.PEM)
    (tmp_path / "root.pem").write_bytes(pem)
    assert (await start(**FULL, SSO_CERTIFICATE_FILE=str(tmp_path / "root.pem"))).connection.certificate == pem.decode()
    (tmp_path / "root.pem").write_text("not a certificate")
    assert (await start(**FULL, SSO_CERTIFICATE_FILE=str(tmp_path / "root.pem"))).connection.certificate == pem.decode()
    assert "SSO_CERTIFICATE_FILE" in caplog.text


@pytest.mark.parametrize("name, value, word", [
    ("SSO_GROUPS", "{not json", "SSO_GROUPS"), ("SSO_GROUPS", '{"/x": ["ALL"]}', "ALL"), ("SSO_GROUPS", '{"/x": ["@everyone"]}', "@everyone"), ("SSO_GROUPS", '["/x"]', "SSO_GROUPS"), ("SSO_ON", "perhaps", "SSO_ON"),
    ("SSO_ADDRESS", "ftp://login.example.org", "SSO_ADDRESS"), ("SSO_CLIENT_ID", "", "SSO_CLIENT_ID"), ("SSO_SCOPES", "profile", "SSO_SCOPES"),
    ("SSO_CERTIFICATE_FILE", "/not/there.pem", "SSO_CERTIFICATE_FILE"), ("SSO_PANEL_GROUPS", '[""]', "SSO_PANEL_GROUPS"),
    ("SSO_GROUPS", '{"/x": ["bad name\\u0000"]}', "SSO_GROUPS"),
])
async def test_a_mistake_is_logged_and_changes_nothing(start, store, caplog, name, value, word):
    assert await start(**{**FULL, name: value}) is None
    assert word in caplog.text and SECRET not in caplog.text
    service = await start(**FULL)
    before = await mapped(store, service)
    now = await start(**{**FULL, name: value})
    assert now == service and await mapped(store, now) == before  # the secret still works, too


async def test_a_name_that_is_taken(start, store, caplog):
    await sso.add_service(store, "keycloak", state="on", connection=Connection("https://other.example.org", "x"))
    await start(**FULL)
    assert len(await sso.services(store)) == 1 and "already" in caplog.text


async def test_a_database_that_fails_doesnt_stop_sauron(start, monkeypatch, caplog):
    async def fail(*_, **__):
        raise RuntimeError("made up")
    monkeypatch.setattr(sso, "add_service", fail)
    await start(**FULL)
    assert "variables" in caplog.text.lower() and SECRET not in caplog.text


async def test_without_the_variables_it_belongs_to_the_control_panel(start):
    service = await start(**FULL)
    now = await start()
    assert now.state == "on" and now.environment is None and now.connection.client_id == service.connection.client_id
    assert environment.given() is False


# Installing

async def test_the_chart_and_compose_have_no_built_in_password():
    values = yaml.safe_load((ROOT / "charts/sauron/values.yaml").read_text())
    assert values["secrets"]["adminPassword"] == ""
    compose = (ROOT / "docker-compose.yml").read_text()
    passed = {line.strip("- \n").split("=")[0] for line in yaml.safe_load(compose)["services"]["api"]["environment"]}
    assert {"ADMIN_USERNAME", "ADMIN_PASSWORD", "CONTROL_PANEL_ADDRESS", "REQUIRE_OWN_SIGN_IN", "SSO_SCOPES", "SSO_CERTIFICATE_FILE", *FULL} <= passed
    for text_ in (compose, (ROOT / "charts/sauron/templates/secret.yaml").read_text()):
        assert "password123" not in text_


async def test_compose_can_leave_everything_out(monkeypatch, start):
    """Compose hands on variables that nobody set as empty ones, or with what it has for that case."""
    import re

    from src.config import Settings
    for line in yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["api"]["environment"]:
        name, _, value = line.partition("=")
        monkeypatch.setenv(name, re.sub(r"\$\{\w+:-(.*?)\}", r"\1", value))
    fresh = Settings(_env_file=None)
    assert fresh.admin_username == "admin" and fresh.require_own_sign_in is False and fresh.control_panel_address == ""
    environment.forget()
    assert environment.given() is False
