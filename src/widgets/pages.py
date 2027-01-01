"""The pages that Sauron shows for widgets: the chat itself, and those with a message."""
from __future__ import annotations

import hashlib
import html
import json
import re
from functools import lru_cache
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse

from src.branding import dressed
from src.config import settings
from src.widgets import address
from src.widgets.store import text_on

STATIC, ADMIN = Path(__file__).parent / "static", Path(__file__).parents[1] / "admin/static"
SCRIPT = "text/javascript"
FILES = {"page.css": (STATIC, "text/css"), "page.js": (STATIC, SCRIPT), "answer.js": (STATIC, SCRIPT), "look.js": (STATIC, SCRIPT), "window.js": (STATIC, SCRIPT),
         "marked.umd.js": (ADMIN / "vendor", SCRIPT), "purify.min.js": (ADMIN / "vendor", SCRIPT), "eye.svg": (ADMIN, "image/svg+xml"), "eye.png": (ADMIN, "image/png")}


@lru_cache
def version(name: str) -> str:
    """Changes with the file. It is part of its address on our pages, so browsers keep a file until there is another one."""
    return hashlib.sha256((FILES[name][0] / name).read_bytes()).hexdigest()[:12]


def _page(name: str, status: int = 200, sites: list[str] | None = None, base: str | None = None, **values) -> HTMLResponse:
    page = re.sub(r'(/static/([\w.]+))"', lambda found: f'{found[1]}?v={version(found[2])}"', dressed((STATIC / name).read_text()))
    page = Template(page).substitute(base=html.escape(urlsplit(address.address()).path if base is None else base), **values)
    return HTMLResponse(page, status, headers={} if sites is None else {"Content-Security-Policy": address.policy(sites)})


def facts(widget) -> dict:
    """What a browser has to know of a widget."""
    return {"slug": widget.slug, "title": widget.title, "greeting": widget.greeting, "questions": list(widget.questions), "signed": widget.who == "signed",
            "color": widget.color, "on_color": text_on(widget.color), "theme": widget.theme, "days": settings.question_history_days, "longest": settings.widget_longest_question}


def chat(widget, preview: str | None = None) -> HTMLResponse:
    """``preview`` is the address of the one in the control panel."""
    shown = facts(widget)
    return _page("page.html", sites=widget.sites if preview is None else ["'self'"], base=preview, title=html.escape(widget.title), widget=html.escape(json.dumps(shown)), preview=" data-preview" if preview else "",
                 **{name: shown[name] for name in ("theme", "color", "on_color")})


def message(title: str, text: str, status: int = 200, button: str = "", sites: list[str] | None = None, about: str = "") -> HTMLResponse:
    """``text`` and ``button`` are HTML. ``about`` are attributes for the script of the small window."""
    return _page("message.html", status, sites, title=html.escape(title), text=text, button=button, about=about)


def not_there() -> HTMLResponse:
    # Any website may show this. Otherwise its visitors would see an error of the browser.
    return message("This chat isn't available", "It was switched off, or its address has changed.", 404, sites=["*"])


def elsewhere(text: str) -> HTMLResponse:
    return message("This chat isn't available here", html.escape(text), 403, sites=["*"])


def ways(*buttons: tuple[str, str]) -> str:
    return '<div class="ways">' + "".join(f'<a class="btn{"" if i else " main"}" href="{html.escape(address.address() + to)}">{html.escape(label)}</a>'
                                          for i, (label, to) in enumerate(buttons)) + "</div>"
