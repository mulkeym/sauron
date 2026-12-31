import pytest_asyncio

from src.config import settings
from src.db.metadata import MetadataStore


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "api_keys", "")
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    await store.init()
    for name in ("network", "field", "security"):
        await store.add_acl_group(name)
    yield store
    await store.engine.dispose()


@pytest_asyncio.fixture
async def ready(store, monkeypatch):
    """A made-up Keycloak that is switched on. /network gives a group, /admins opens the control panel."""
    from types import SimpleNamespace

    from src.sso import sign_in, store as sso
    from src.sso.oidc import Connection
    from tests.test_sso.standin import ADDRESS, Service, connected
    monkeypatch.setattr(settings, "control_panel_address", "https://sauron.example.org")
    monkeypatch.setattr(settings, "figure_public_base_url", "https://chat.example.org/sauron")
    monkeypatch.setattr(settings, "figure_link_signing_secret", "a-made-up-secret-for-tests-of-the-page")
    monkeypatch.setattr(settings, "session_minutes", 60)
    there = connected(monkeypatch, Service())
    there.person["groups"] = ["/network", "/admins", "/wiki"]
    service = await sso.add_service(store, "Keycloak", state="on", connection=Connection(ADDRESS, "sauron", "made-up-secret", field="groups"))
    if await store.get_acl_group("network") is None:  # the stores of other tests
        await store.add_acl_group("network")
    for value, how in (("/network", {"gives": ["network"]}), ("/admins", {"panel": True})):
        await sso.map_group(store, (await sso.add_company_group(store, service.id, value)).id, **how)

    async def go(place="panel", next="", browser="b" * 43, purpose="sign-in", back=None, **changes):
        """The whole way of one browser."""
        url = await sign_in.start(store, await sso.service(store, service.id), place, next, browser, purpose)
        return await sign_in.arrive(store, changes.pop("at", place), {**there.sign_in(url), **(back or {})}, changes.pop("with_browser", browser))
    sign_in.tries.clear()
    return SimpleNamespace(store=store, there=there, id=service.id, go=go)
