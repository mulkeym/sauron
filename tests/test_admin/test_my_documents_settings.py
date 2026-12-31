"""Where administrators see and set the address of the page "My documents"."""
import json
import re

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from src.admin import routes
from src.admin import settings_catalog as catalog
from src.config import DIAGRAM_LINK_FIELDS, Settings, _load_persisted_settings, settings
from src.documents_page import links
from tests.test_admin.test_dataset_access import library  # noqa: F401
from tests.test_admin.test_dataset_page import words

pytestmark = pytest.mark.asyncio
PAGE, SAVE = "/admin/settings/my-documents", "/admin/api/settings/my-documents"
PLAIN = "http://sauron.example.org:8880"


@pytest_asyncio.fixture
async def panel(library, monkeypatch, tmp_path):  # noqa: F811
    """The control panel of a Sauron that nothing is set up on yet."""
    before = settings.model_dump()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "data/settings.json")
    for name in DIAGRAM_LINK_FIELDS:
        monkeypatch.delenv(name.upper(), raising=False)
    settings.figure_public_base_url = settings.figure_link_signing_secret = settings.source_originals_dir = ""
    monkeypatch.setattr(routes, "get_metadata_store", lambda: library.store)
    app = FastAPI()
    app.include_router(routes.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sauron.test") as client:
        client.cookies.set("sauron_session", routes._create_session())
        library.client = client

        async def save(address=None, **fields):
            return await client.post(SAVE, data=({} if address is None else {"address": address}) | fields)
        library.save_address = save

        async def shown(path=PAGE):
            return (await client.get(path)).text
        library.shown = shown
        library.saved = lambda: json.loads(catalog.SETTINGS_PATH.read_text())
        yield library
    for name, value in before.items():
        setattr(settings, name, value)


async def test_one_address_turns_the_page_on(panel):
    off = await panel.shown()
    assert re.search(r"My documents Off", words(off)) and not links.enabled()
    response = await panel.save_address(PLAIN)
    assert response.status_code == 303 and response.headers["location"].startswith(PAGE)
    assert links.enabled() and links.address() == PLAIN + "/my-documents"
    page = await panel.shown()
    # With the final slash, because proxies are often told to pass on only what is below /my-documents/.
    assert re.search(r"My documents On", words(page)) and f'href="{PLAIN}/my-documents/"' in page
    assert panel.saved()["figure_public_base_url"] == PLAIN


async def test_sauron_makes_the_signing_secret_once_and_never_shows_it(panel):
    await panel.save_address(PLAIN)
    secret = settings.figure_link_signing_secret
    assert len(secret) >= 32 and panel.saved()["figure_link_signing_secret"] == secret
    await panel.save_address("https://sauron.example.org")
    assert settings.figure_link_signing_secret == secret, "a new one would end every link and session"
    assert secret not in await panel.shown()


async def test_the_address_is_shown_where_datasets_are_managed(panel):
    dataset = f"/admin/datasets/{panel.dataset.id}"
    for path in ("/admin/datasets", dataset):
        page = await panel.shown(path)
        assert "/my-documents/\"" not in page.replace(f'href="{PAGE}"', "") and f'href="{PAGE}"' in page, path
    await panel.save_address(PLAIN)
    for path in ("/admin/datasets", dataset):
        page = await panel.shown(path)
        assert f'href="{PLAIN}/my-documents/"' in page and f'href="{PAGE}"' in page, path


@pytest.mark.parametrize("typed", [PLAIN + "/", f"  {PLAIN}/my-documents ", PLAIN + "/my-documents/"])
async def test_the_whole_address_of_the_page_can_be_pasted(panel, typed):
    await panel.save_address(typed)
    assert settings.figure_public_base_url == PLAIN


@pytest.mark.parametrize("typed, says", [
    ("sauron.example.org:8880", "http://"), ("192.0.2.10", "http://"), ("ftp://sauron.example.org", "http://"),
    ("http://", "can't be used"), ("https://sauron.example.org/?a=1", "can't be used"), ("https://me:pw@sauron.example.org", "can't be used"),
    ("http://sauron.example.org:port", "can't be used"), ('https://x.example/"><script>', "can't be used")])
async def test_a_wrong_address_is_explained_and_changes_nothing(panel, typed, says):
    await panel.save_address(PLAIN)
    before = panel.saved()
    response = await panel.save_address(typed)
    assert response.status_code == 422 and says in words(response.text).replace("&#39;", "'")
    assert "<script>\">" not in response.text and '"><script>' not in response.text
    assert panel.saved() == before and links.address() == PLAIN + "/my-documents"
    # The browser is now at the address of the form. Going there again leads back to the page.
    assert (await panel.client.get(SAVE)).headers["location"] == PAGE


@pytest.mark.parametrize("in_environment", [False, True])
async def test_a_wrong_upload_size_is_explained(panel, monkeypatch, in_environment):
    if in_environment:
        monkeypatch.setenv("FIGURE_PUBLIC_BASE_URL", PLAIN)
        settings.figure_public_base_url = PLAIN
    for typed in ("0", "many", "1.5"):
        response = await panel.save_address(None if in_environment else PLAIN, documents_page_max_mb=typed)
        assert response.status_code == 422 and re.search(r'role="alert">[^<]*whole number from 1 to 102400', response.text), typed
    assert not catalog.SETTINGS_PATH.exists() and settings.documents_page_max_mb == 100


async def test_links_are_kept_from_models_however_the_address_is_typed(panel):
    await panel.save_address("HTTPS://Sauron.example.org")
    link = await links.new_link(panel.store, "ana", ["ops"])
    assert link.startswith("https://") and link not in links.without_links(f"[Open]({link})")


async def test_an_empty_address_turns_it_off(panel):
    await panel.save_address(PLAIN)
    await panel.save_address("")
    assert not links.enabled() and re.search(r"My documents Off", words(await panel.shown()))


HERE, THERE = "https://chat.example.org/sauron", "https://other.example.org"


@pytest.fixture
def from_environment(panel, monkeypatch):
    """A Sauron that was started with the address in its environment."""
    monkeypatch.setenv("FIGURE_PUBLIC_BASE_URL", HERE)
    settings.figure_public_base_url = HERE
    return panel


def after_restart():
    return _load_persisted_settings(Settings())


async def test_an_address_from_the_environment_can_be_changed_here(from_environment):
    page = await from_environment.shown()
    assert re.search(rf'name="address" value="{HERE}"', page) and "FIGURE_PUBLIC_BASE_URL" in page
    assert (await from_environment.save_address(THERE)).status_code == 303
    assert settings.figure_public_base_url == after_restart().figure_public_base_url == THERE
    page = await from_environment.shown()
    assert f'href="{THERE}/my-documents/"' in page and f'name="address" value="{THERE}"' in page
    assert f"<code>{HERE}</code>" in page, "what the environment says stays visible"


async def test_an_address_that_nobody_changed_here_follows_the_environment(from_environment, monkeypatch):
    await from_environment.save_address(HERE, documents_page_max_mb="250")
    assert "figure_public_base_url" not in from_environment.saved()
    monkeypatch.setenv("FIGURE_PUBLIC_BASE_URL", THERE)
    assert after_restart().figure_public_base_url == THERE and after_restart().documents_page_max_mb == 250


async def test_an_address_set_here_stays_when_the_environment_changes(from_environment, monkeypatch):
    await from_environment.save_address(THERE)
    monkeypatch.setenv("FIGURE_PUBLIC_BASE_URL", THERE)  # the same one by chance, while something else is saved
    await from_environment.save_address(THERE, documents_page_max_mb="250")
    monkeypatch.setenv("FIGURE_PUBLIC_BASE_URL", HERE)
    assert after_restart().figure_public_base_url == THERE


async def test_an_empty_address_goes_back_to_the_one_from_the_environment(from_environment):
    await from_environment.save_address(THERE)
    assert (await from_environment.save_address("")).status_code == 303
    assert settings.figure_public_base_url == after_restart().figure_public_base_url == HERE and links.enabled()
    assert f'name="address" value="{HERE}"' in await from_environment.shown()


async def test_an_address_without_a_secret_says_so_and_saving_adds_one(panel, monkeypatch):
    monkeypatch.setenv("FIGURE_PUBLIC_BASE_URL", PLAIN)
    settings.figure_public_base_url = PLAIN
    assert re.search(r"My documents Off.*signing secret", words(await panel.shown()))
    await panel.save_address()
    assert links.enabled()


async def test_a_secret_from_the_environment_is_not_replaced_or_saved(panel, monkeypatch):
    secret = "environment-only-secret-that-is-long-enough"
    monkeypatch.setenv("FIGURE_LINK_SIGNING_SECRET", secret)
    settings.figure_link_signing_secret = secret
    await panel.save_address(PLAIN)
    assert links.enabled() and settings.figure_link_signing_secret == secret
    assert secret not in catalog.SETTINGS_PATH.read_text()


@pytest.mark.parametrize("address, says", [
    ("http://localhost:8880", "only works on the computer"), ("http://127.0.0.1:8880", "only works on the computer"),
    ("http://[::1]:8880", "only works on the computer"), ("http://0.0.0.0:8880", "only works on the computer"),
    (PLAIN, "isn't encrypted"), ("https://sauron.example.org", None)])
async def test_it_warns_about_addresses_that_may_not_do(panel, address, says):
    await panel.save_address(address)
    text = words(await panel.shown()).replace("&#39;", "'")
    for warning in ("only works on the computer", "isn't encrypted"):
        assert (warning in text) == (warning == says), warning


async def test_it_says_what_else_is_missing(panel):
    await panel.save_address(PLAIN)
    text = words(await panel.shown()).replace("&#39;", "'")
    assert "No dataset has a managing group" in text and "can't be downloaded or read again" in text
    await panel.save(managing=["ops"])
    settings.source_originals_dir = "/somewhere/private"
    text = words(await panel.shown()).replace("&#39;", "'")
    assert "No dataset has a managing group" not in text and "can't be downloaded or read again" not in text


async def test_only_administrators_see_or_change_it(panel):
    panel.client.cookies.clear()
    assert (await panel.client.get(PAGE)).status_code == 302
    assert (await panel.save_address("https://evil.example")).status_code == 401
    panel.client.cookies.set("sauron_session", routes._create_session())
    assert (await panel.client.post(SAVE, data={"address": "https://evil.example"}, headers={"Origin": "https://evil.example"})).status_code == 403
    assert not catalog.SETTINGS_PATH.exists()


async def test_the_page_needs_nothing_from_the_internet(panel):
    """The form is a plain one, so it also works where the browser reaches only Sauron."""
    form = re.search(r"<form[^>]*>", (await panel.shown()).split('<nav aria-label="Settings">')[1])[0]
    assert 'method="post"' in form and f'action="{SAVE}"' in form and "hx-" not in form
