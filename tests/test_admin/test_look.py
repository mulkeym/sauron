"""All pages of the control panel share one look, in light and dark.

Colours are named once, in style.css. A page that brings its own, or its own styles,
looks out of place and is often unreadable in the other theme.
"""
import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.datasets.everyone import named, without_open

ADMIN = Path(__file__).resolve().parents[2] / "src/admin"
TEMPLATES = sorted((ADMIN / "templates").glob("*.html"))
SCRIPTS = sorted((ADMIN / "static").glob("*.js"))
ROUTES = sorted(ADMIN.glob("*routes.py"))
LOOK = (ADMIN / "static/style.css").read_text()
JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
STYLE = re.compile(r"""\bstyle\s*=\s*\\?(["'])(.*?)\\?\1""", re.S)
# An attribute such as hx-target="#add" names a part of the page, not a colour.
COLOUR = re.compile(r"""(?:(?<!=)["'`(:]|(?:fill|stroke|color)=["'])\s*(#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8}))\b|\b(rgba?\([\d., ]+\))""", re.I)


def own_styles(text):
    """Styles written into a tag. Handing over a number as `--share: 40%` is fine."""
    return [style for _, style in STYLE.findall(JINJA.sub("0", text))
            if not all(part.strip().startswith("--") for part in style.split(";") if part.strip())]


def fixed_colours(text):
    return [one or other for one, other in COLOUR.findall(text)]


def classes(text):
    plain = JINJA.sub(" ", text)
    return {name for _, names in re.findall(r"""\bclass\s*=\s*\\?(["'])(.*?)\\?\1""", plain, re.S) for name in names.split()
            if re.fullmatch(r"[A-Za-z][\w-]*", name)}


def _name(path):
    return path.name


def test_the_checks_notice_what_they_look_for():
    assert own_styles('<p style="color:red">') and own_styles("<p style='margin:0; --x: 1'>")
    assert not own_styles('<i style="--share: {{ share }}%"></i>')
    assert fixed_colours("a = '#0a0a1a'") and fixed_colours("x: rgba(0,0,0,.5)") and fixed_colours('<b style="color:#fff">')
    assert not fixed_colours('<a href="#page">') and not fixed_colours('hx-target="#add"')
    assert classes('<p class="note {% if bad %}bad{% endif %} {{ more }}">') == {"note", "bad"}


@pytest.mark.parametrize("path", TEMPLATES + SCRIPTS + ROUTES, ids=_name)
def test_styles_and_colours_come_from_the_style_sheet(path):
    text = path.read_text()
    assert own_styles(text) == []
    assert fixed_colours(text) == []


def test_the_style_sheet_names_each_colour_once_for_light_and_dark():
    themes, rest = re.split(r"\n/\* Basics \*/", LOOK)
    light, dark = themes.split('[data-theme="dark"]')
    named = lambda text: set(re.findall(r"(--[\w-]+):", text))
    assert named(light) == named(dark)
    assert fixed_colours(rest) == []
    assert set(re.findall(r"var\((--[\w-]+)\)", rest)) - named(light) == {"--from", "--n", "--share", "--tiles"}  # numbers a page hands over


def test_every_class_is_in_the_style_sheet_or_used_by_a_script():
    known = set(re.findall(r"\.([A-Za-z][\w-]*)", LOOK))
    scripts = "\n".join(path.read_text() for path in SCRIPTS + TEMPLATES)
    used = {name for path in TEMPLATES + ROUTES for name in classes(path.read_text())}
    assert sorted(name for name in used - known if f".{name}" not in scripts) == []


@pytest.mark.parametrize("path", ROUTES, ids=_name)
def test_values_only_reach_a_page_through_templates(path):
    """Templates escape what they show. Text put together in Python doesn't, so a file name could bring a script."""
    built = re.findall(r"""\bf(?:'''|\"\"\"|'|")\s*<[^\n]*""", path.read_text())
    assert [line for line in built if "status-{" not in line] == []


@pytest.mark.parametrize("path", TEMPLATES, ids=_name)
def test_pages_are_whole(path):
    pages = Environment(loader=FileSystemLoader(path.parent), autoescape=select_autoescape())
    pages.filters.update(named=named, typed=without_open)
    pages.get_template(path.name)
    text = JINJA.sub("", path.read_text())
    for tag in ("div", "table", "form", "section", "details", "button", "select", "dl", "ul", "main", "label", "p"):
        assert len(re.findall(rf"<{tag}[\s>]", text)) == len(re.findall(rf"</{tag}>", text)), tag
