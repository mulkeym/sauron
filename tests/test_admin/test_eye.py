"""One eye and one full name: on every page, and as the icon of every tab."""
import re
import struct
from pathlib import Path

import pytest

from src.documents_page import routes as documents_page
from tests.test_admin.test_overview import HOSTILE, panel, smuggled_pictures  # noqa: F401  (panel is a fixture)
from tests.test_admin.test_shell import MENU, UNDER_SETTINGS, a_graph  # noqa: F401  (a fixture)

STATIC = Path(__file__).resolve().parents[2] / "src/admin/static"
FULL_NAME = "Structured Agentic Unified Retrieval Over Networks"
ICONS = [("icon", "eye.png"), ("icon", "eye.svg"), ("apple-touch-icon", "eye.png")]


def icons(html):
    return re.findall(r'<link rel="([a-z-]*icon)"[^>]*href="[^"]*?([\w.-]+)(?:\?v=\w+)?"', html)


def shown(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", re.sub(r"<head>.*?</head>", "", html, flags=re.S)))


@pytest.mark.parametrize("path", [*MENU, *UNDER_SETTINGS])
def test_every_page_of_the_control_panel_shows_the_eye_and_the_full_name(panel, path):
    page = panel.get(path).text
    assert icons(page) == ICONS
    assert re.search(r'<div class="rail">\s*<a class="brand" href="/admin/">\s*<img src="/admin/static/eye.svg\?', page)
    assert re.search(r'<div class="small-nav">\s*<img src="/admin/static/eye.svg\?', page)  # narrow windows have no menu
    assert f"SAURON {FULL_NAME}" in shown(page)


def test_the_first_letters_of_the_full_name_are_marked(panel):
    name = re.search(r'<span class="full-name">(.*?)</span>', panel.get("/admin/").text, re.S)[1]
    assert "".join(re.findall(r"<b>(.)</b>", name)) == "SAURON"


def test_signing_in_shows_the_same(panel):
    panel.cookies.clear()
    page = panel.get("/admin/login").text
    assert icons(page) == ICONS and '<img src="/admin/static/eye.svg?' in page
    assert f"SAURON {FULL_NAME}" in shown(page)


@pytest.mark.parametrize("name", ["page.html", "message.html"])
def test_my_documents_shows_the_same_eye(name):
    page = (documents_page.STATIC / name).read_text()
    assert icons(page) == ICONS and re.search(r'<img [^>]*src="[^"]*static/eye.svg"', page)
    for icon in ("eye.svg", "eye.png"):  # the very file of the control panel, not a copy that can fall behind
        assert documents_page.file_of(icon) == STATIC / icon


def test_a_file_opened_in_a_tab_of_its_own_gets_the_eye(panel):
    """Browsers then ask for /favicon.ico, without a key."""
    panel.cookies.clear()
    icon = panel.get("/favicon.ico")
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/png"
    assert icon.content == (STATIC / "eye.png").read_bytes()
    assert panel.post("/favicon.ico").status_code == 403


def test_the_picture_for_browsers_without_drawings_is_square_and_see_through():
    data = (STATIC / "eye.png").read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, _, kind = struct.unpack(">IIBB", data[16:26])
    assert (width, height, kind) == (180, 180, 6)


def test_the_eye_is_the_only_picture_that_other_tests_let_through(panel):
    page = panel.get("/admin/").text
    assert page.count("<img") == 2 and not smuggled_pictures(page)
    eye = re.search('<img [^>]*', page)[0]
    for bad in (HOSTILE, "<IMG src=x>", '<img src="/admin/static/eye.svg" onerror="alert(1)">', eye + ' onload="alert(1)">'):
        assert smuggled_pictures(page + bad), bad
