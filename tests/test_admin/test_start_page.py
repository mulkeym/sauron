"""The ways to "My documents" from Sauron's own pages: the start page, the sign-in, the menu, and the page for people without the right to the control panel."""
import html
import re

import pytest

from src.config import settings
from src.sso import store as sso
from tests.test_admin.test_overview import panel as overview  # noqa: F401  (a fixture)
from tests.test_admin.test_sign_in import panel  # noqa: F401  (a fixture)
from tests.test_sso.conftest import ready, store  # noqa: F401

FILES = "https://files.example.org/sauron"
MY_DOCUMENTS = FILES + "/my-documents/"


@pytest.fixture
def reachable(monkeypatch):
    """"My documents" has an address."""
    monkeypatch.setattr(settings, "figure_public_base_url", FILES)
    monkeypatch.setattr(settings, "figure_link_signing_secret", "s" * 48)


@pytest.fixture
def unreachable(monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "")


def links(page):
    """Where its links lead, with their words."""
    return {html.unescape(a): " ".join(re.sub(r"<[^>]+>", " ", words).split()) for a, words in re.findall(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)}


@pytest.mark.asyncio
async def test_the_bare_address_lets_people_choose(panel, reachable):  # noqa: F811
    page = await panel.client.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    there = links(page.text)
    assert list(there) == [MY_DOCUMENTS, "/admin/"], "the files first, because more people need them"
    assert there[MY_DOCUMENTS].startswith("My documents") and there["/admin/"].startswith("Control panel")
    assert page.headers["cache-control"] == "no-store"
    assert (await panel.client.head("/")).status_code == 200


@pytest.mark.asyncio
async def test_with_only_the_control_panel_there_is_nothing_to_choose(panel, unreachable):  # noqa: F811
    answer = await panel.client.get("/")
    assert (answer.status_code, answer.headers["location"]) == (302, "/admin/")


@pytest.mark.asyncio
async def test_only_the_page_itself_is_public(panel, reachable):  # noqa: F811
    for method, path in (("POST", "/"), ("DELETE", "/"), ("GET", "/start"), ("GET", "/docs"), ("GET", "/api/health")):
        assert (await panel.client.request(method, path)).status_code == 403, (method, path)


@pytest.mark.asyncio
async def test_the_sign_in_shows_the_way_too(panel, reachable):  # noqa: F811
    for path in ("/admin/login?choose=1", "/admin/emergency"):
        assert links((await panel.client.get(path)).text)[MY_DOCUMENTS] == "Open My documents", path
    wrong = await panel.client.post("/admin/emergency", data={"username": "admin", "password": "wrong"})
    assert wrong.status_code == 401 and MY_DOCUMENTS in links(wrong.text)


@pytest.mark.asyncio
async def test_without_an_address_the_sign_in_is_as_before(panel, unreachable):  # noqa: F811
    page = (await panel.client.get("/admin/login?choose=1")).text
    assert "My documents" not in page and "Sign in with Keycloak" in page


@pytest.mark.asyncio
async def test_people_without_the_right_to_the_control_panel_get_the_way(panel, reachable):  # noqa: F811
    for group in await sso.company_groups(panel.store, panel.id):
        await sso.map_group(panel.store, group.id, panel=False)
    refused = await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    assert refused.status_code == 403
    assert links(refused.text)[MY_DOCUMENTS] == "Open My documents"


def test_the_menu_has_it_in_a_tab_of_its_own(overview, reachable):  # noqa: F811
    page = overview.get("/admin/").text
    menu = re.search(r'<nav aria-label="Pages">.*?</nav>', page, re.S)[0]
    entry = re.search(r'<a [^>]*href="' + re.escape(MY_DOCUMENTS) + r'"[^>]*>.*?</a>', menu, re.S)[0]
    assert 'target="_blank"' in entry and 'rel="noopener"' in entry and "My documents" in entry and "aria-current" not in entry
    assert f'<option value="{MY_DOCUMENTS}">My documents</option>' in page


def test_without_an_address_the_menu_is_as_before(overview, unreachable):  # noqa: F811
    assert "My documents" not in re.search(r'<nav aria-label="Pages">.*?</nav>', overview.get("/admin/").text, re.S)[0]
