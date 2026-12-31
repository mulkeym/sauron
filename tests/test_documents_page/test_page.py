"""The served files work under the page's own content policy, and ask no other site for anything."""
import re
from pathlib import Path

import pytest

from src.documents_page import routes, view

STATIC = Path(routes.__file__).parent / "static"
TEXTS = {p.name: p.read_text() for p in STATIC.iterdir()}


def test_every_file_is_served_or_a_page():
    assert set(TEXTS) == {*routes.FILES, "page.html", "message.html"} - {*routes.ICONS}


@pytest.mark.parametrize("name", sorted(TEXTS))
def test_nothing_comes_from_another_site(name):
    assert not re.search(r"https?://|//[a-z0-9-]+\.[a-z]|@import|url\(", TEXTS[name])


@pytest.mark.parametrize("name", ["page.html", "message.html", "page.js"])
def test_nothing_is_inline(name):
    text = TEXTS[name]
    assert not re.search(r"<style|\sstyle\s*=\s*[\"'`]|\son[a-z]+\s*=\s*[\"'`]|javascript:|\beval\(|new Function", text)
    assert all(re.search(r"\ssrc=", tag) for tag in re.findall(r"<script[^>]*>", text))


def test_the_page_sends_only_what_security_filters_let_through():
    """They commonly stop a bare PDF as a body, and every method but GET and POST."""
    script = TEXTS["page.js"]
    assert set(re.findall(r'(?:ask|\.open)\("([A-Z]+)"', script)) == {"GET", "POST"} and "DELETE" not in script
    assert re.findall(r"\.send\((.*?)\);", script.split("function request(")[1]) == ["body ? form : null"]


def test_every_sign_is_drawn():
    drawn = set(re.findall(r'<symbol id="([\w-]+)"', TEXTS["page.html"]))
    used = set(re.findall(r'href="#([\w-]+)"', TEXTS["page.html"])) | set(re.findall(r'icon\("([\w-]+)"\)', TEXTS["page.js"]))
    used |= {sign for sign in re.findall(r'\["([\w-]+)", "[A-Z]', TEXTS["page.js"].split("const DOES = ")[1].split(";")[0])}
    assert used and used <= drawn


def test_the_page_knows_every_state_and_action():
    source = Path(view.__file__).read_text()
    states = set(re.findall(r'"state": "(\w+)"', source)) | {"failed", "interrupted"}
    order = set(re.findall(r'"(\w+)"', TEXTS["page.js"].split("const ORDER = ")[1].split("]")[0]))
    assert states <= order
    does = TEXTS["page.js"].split("const DOES = ")[1].split("};")[0]
    for action in ("replace", "again", "download", "delete", "cancel", "dismiss"):
        assert f'"{action}"' in source and f"{action}: [" in does

