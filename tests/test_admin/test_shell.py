"""The frame of all pages: every page is in the menu, opens, and shows where one is."""
import re

import pytest

from tests.test_admin.test_overview import panel  # noqa: F401  (a fixture)

MENU = {
    "/admin/": "Overview", "/admin/questions": "Questions", "/admin/playground": "Playground", "/admin/datasets": "Datasets",
    "/admin/documents": "Documents", "/admin/queue": "Reading queue", "/admin/diagrams": "Diagrams", "/admin/knowledge-graph": "Knowledge graph",
    "/admin/settings": "Settings", "/admin/widgets": "Widgets", "/admin/connectors": "Connectors", "/admin/audit": "Audit log"}
SETTINGS = ["/admin/settings/" + name for name in ("sign-on", "security", "my-documents", "models", "answers", "profiles", "retrieval", "system", "maintenance", "advanced")]
UNDER_SETTINGS = SETTINGS + ["/admin/categories", "/admin/proposals", "/admin/hints"]


def _here(html, label):
    """What the menu with this label marks as the current page."""
    menu = re.search(rf'<nav aria-label="{label}">.*?</nav>', html, re.S)[0]
    return re.findall(r'href="([^"]+)"\s+aria-current="page"', menu)


@pytest.fixture(autouse=True)
def a_graph(monkeypatch):
    from unittest.mock import AsyncMock
    from src.knowledge import graph_rag
    monkeypatch.setattr(graph_rag, "load_graph_for_ui", AsyncMock(return_value=([], [])))


@pytest.mark.parametrize("path", MENU)
def test_each_page_of_the_menu_opens_and_is_marked(panel, path):
    page = panel.get(path)
    assert page.status_code == 200
    assert _here(page.text, "Pages") == [path]
    assert len(re.findall("<h1", page.text)) == 1 and "- Sauron</title>" in page.text
    menu = re.search(r'<nav aria-label="Pages">.*?</nav>', page.text, re.S)[0]
    assert re.findall(r"</svg>([^<]+)</a>", menu) == list(MENU.values())
    # Narrow windows have a list to choose from in place of the menu.
    assert re.search(rf'<option value="{path}" selected>{MENU[path]}</option>', page.text)


@pytest.mark.parametrize("path", UNDER_SETTINGS)
def test_each_settings_page_opens_and_is_marked_in_both_menus(panel, path):
    page = panel.get(path)
    assert page.status_code == 200
    assert _here(page.text, "Pages") == ["/admin/settings"]
    assert _here(page.text, "Settings") == [path]


@pytest.mark.parametrize("path", [*MENU, *UNDER_SETTINGS])
def test_no_page_opens_without_a_login(panel, path):
    panel.cookies.clear()
    reply = panel.get(path, follow_redirects=False)
    assert reply.status_code in (302, 307)
    assert "Which VLANs" not in reply.text
