"""After an update no browser may show a new page with the old style or old scripts it has stored."""
import hashlib
import re
from pathlib import Path

import pytest
from jinja2 import DictLoader, Environment

from src.admin import assets
from tests.test_admin.test_overview import panel  # noqa: F401  (a fixture)
from tests.test_admin.test_shell import MENU, UNDER_SETTINGS, a_graph  # noqa: F401  (a fixture)

STATIC = Path(assets.__file__).parent / "static"


def mark(name):
    return hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]


@pytest.mark.parametrize("path", ["/admin/login", *MENU, *UNDER_SETTINGS])
def test_every_file_a_page_names_carries_the_mark_of_its_content(panel, path):
    if path == "/admin/login":
        panel.cookies.clear()
    named = re.findall(r'"/admin/static/([^"?#]+)(?:\?v=([0-9a-f]+))?(?:#[^"]*)?"', panel.get(path).text)
    assert {"style.css", "theme.js", "eye.svg"} <= {name for name, _ in named}
    assert [(name, given) for name, given in named if given != mark(name)] == []


def test_the_marked_address_works(panel):
    address = re.search(r'href="(/admin/static/style\.css[^"]*)"', panel.get("/admin/").text)[1]
    assert "?v=" in address and panel.get(address).content == (STATIC / "style.css").read_bytes()


def test_another_content_gives_another_address(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "STATIC", tmp_path)

    def page(style):
        (tmp_path / "a.css").write_text(style)
        assets.mark.cache_clear()
        env = Environment(loader=DictLoader({"page": '<link href="/admin/static/a.css"><use href="/admin/static/a.css#{{ x }}"/>'}), extensions=[assets.Marked])
        return env.get_template("page").render(x="up")
    try:
        first, second = page("a { color: red }"), page("a { color: blue }")
    finally:
        assets.mark.cache_clear()
    assert first != second and re.fullmatch(r'<link href="/admin/static/a\.css\?v=\w{12}"><use href="/admin/static/a\.css\?v=\w{12}#up"/>', first)


def test_browsers_ask_whether_a_stored_file_is_still_right(panel):
    """For files that scripts name themselves, without a mark."""
    first = panel.get("/admin/static/icons.svg")
    assert first.headers["cache-control"] == "no-cache"
    again = panel.get("/admin/static/icons.svg", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"
