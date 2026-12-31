"""The control panel must work on a network without internet access.

A browser may only load scripts, styles, fonts and pictures from Sauron itself.
Links that a person clicks (`<a href>`) and example addresses in form fields are fine.
"""
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
TEMPLATES = SRC / "admin/templates"
STATIC = SRC / "admin/static"
VENDOR = STATIC / "vendor"

OUTSIDE = re.compile(r"\s*(?:[a-z][a-z0-9+.-]*:)?//", re.I)  # https://host, //host
OUTSIDE_IN_CODE = re.compile(r"""\b(?:https?|wss?)://[^\s"'`)]+|["'`(]\s*//[\w-]+(?:\.[\w-]+)+[^\s"'`)]*""", re.I)
XML_NAMES = ("http://www.w3.org/",)  # names of formats, never loaded
LOADING_ATTRIBUTES = {"src", "srcset", "poster", "data", "background", "action", "formaction",
                      "hx-get", "hx-post", "hx-put", "hx-patch", "hx-delete"}
JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)


class _Loads(HTMLParser):
    """Collects every address a browser would load by itself."""

    def __init__(self):
        super().__init__()
        self.found = []
        self._code = False

    def handle_starttag(self, tag, attrs):
        self._code = tag in ("script", "style")
        for name, value in attrs:
            value = value or ""
            loads = name in LOADING_ATTRIBUTES or (name in ("href", "xlink:href") and tag not in ("a", "area"))
            if loads and any(OUTSIDE.match(part) for part in value.split(",")):
                self.found.append(value.strip())
            elif name == "style" or name.startswith("on"):
                self.found += outside_in_code(value)

    def handle_endtag(self, tag):
        self._code = False

    def handle_data(self, data):
        if self._code:
            self.found += outside_in_code(data)


def outside_in_code(text):
    found = [match.strip("\"'`( ") for match in OUTSIDE_IN_CODE.findall(text)]
    return [address for address in found if not address.startswith(XML_NAMES)]


def outside_in_html(text):
    parser = _Loads()
    parser.feed(JINJA.sub("x", text))
    parser.close()
    return parser.found


def _name(path):
    return str(path.relative_to(SRC))


@pytest.mark.parametrize("page", [
    '<script src="https://cdn.example.com/a.js"></script>',
    '<script src="//cdn.example.com/a.js"></script>',
    "<script defer src=//cdn.example.com/a.js></script>",
    '{% if a > b %}<script src="https://cdn.example.com/{{ version }}.js"></script>{% endif %}',
    '<link rel="stylesheet" href="https://cdn.example.com/a.css">',
    '<link rel="preconnect" href="//fonts.example.com">',
    '<img srcset="/a.png 1x, https://cdn.example.com/a.png 2x">',
    '<iframe src="https://example.com"></iframe>',
    '<style>@import "//cdn.example.com/a.css";</style>',
    '<style>@font-face { src: url(https://fonts.example.com/a.woff2) }</style>',
    '<div style="background: url(//cdn.example.com/a.png)"></div>',
    "<script>import('https://cdn.example.com/a.js')</script>",
    "<script>s.src = '//cdn.example.com/a.js'</script>",
    '<button hx-get="https://example.com/x">x</button>',
])
def test_the_check_notices_outside_addresses(page):
    assert outside_in_html(page)


@pytest.mark.parametrize("page", [
    '<script src="/admin/static/vendor/a.js"></script>',
    '<a href="https://example.com/guide">Guide</a>',
    '<input placeholder="https://example.com/page1">',
    '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    "<script>document.createElementNS('http://www.w3.org/2000/svg', 'g') // a note</script>",
])
def test_the_check_allows_links_and_examples(page):
    assert not outside_in_html(page)


@pytest.mark.parametrize("template", sorted(TEMPLATES.rglob("*.html")), ids=_name)
def test_templates_load_nothing_from_other_hosts(template):
    assert outside_in_html(template.read_text()) == []


def test_own_scripts_and_styles_load_nothing_from_other_hosts():
    files = [path for path in STATIC.rglob("*")
             if path.suffix in (".js", ".css", ".svg") and VENDOR not in path.parents]
    assert files
    assert {_name(path): found for path in files if (found := outside_in_code(path.read_text()))} == {}


def test_html_built_in_python_loads_nothing_from_other_hosts():
    tag = re.compile(r"""<(?:script|link|img|iframe)\b[^>]*?\b(?:src|href)\s*=\s*\\?["']?\s*(?:https?:)?//[^\s"'>]+""", re.I)
    assert {_name(path): found for path in SRC.rglob("*.py") if (found := tag.findall(path.read_text()))} == {}


def test_static_files_named_in_templates_exist():
    named = {name for path in TEMPLATES.rglob("*.html")
             for name in re.findall(r'(?:src|href)="/admin/static/([^"?{#]+)', path.read_text())}
    assert named
    assert sorted(name for name in named if not (STATIC / name).is_file()) == []


def test_vendored_files_match_the_readme():
    """Each file has its SHA-256 in the README, so a changed or unlisted file is noticed."""
    listed = dict(re.findall(r"^- `([^`]+)`:.*SHA-256 `([0-9a-f]{64})`", (VENDOR / "README.md").read_text(), re.M))
    actual = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
              for path in VENDOR.iterdir() if path.name != "README.md"}
    assert actual == listed
