"""Chat widgets in the database, and what can be one.

Every function takes the metadata store first, like the rest of Sauron's features beside it.
"""
from __future__ import annotations

import ipaddress
import re
import unicodedata

import idna
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from src.datasets.everyone import is_open
from src.db.models import Widget, WidgetQuestion
from src.sso import store as sso
from src.widgets import address

RESERVED = {"static", "check", "signed-in"}  # addresses under /widgets
BLANK = {"name": "", "title": "Ask a question", "greeting": "I answer from our documents and show where it says so.", "questions": [], "datasets": [], "who": "signed",
         "from_where": "listed", "networks": [], "sites": [], "per_person": 30, "per_day": 1000, "at_once": 2, "color": "#0b6477", "picture": "bubble", "corner": "right", "theme": "device"}
CHOICES = {"who": ("signed", "anyone"), "from_where": ("listed", "anywhere"), "picture": ("bubble", "eye"), "corner": ("right", "left"), "theme": ("device", "light", "dark")}
LENGTHS = {"name": 100, "title": 100, "greeting": 1000}
LARGEST = {"per_person": 100_000, "per_day": 1_000_000, "at_once": 100}
# As the audit log names them. Of those about access, it has the new value too.
CALLED = {"who": "who can use it", "datasets": "datasets", "from_where": "from where", "networks": "networks", "sites": "sites", "per_person": "questions per person", "per_day": "questions per day",
          "at_once": "answered at the same time", "name": "name", "title": "title", "greeting": "greeting", "questions": "suggested questions", "color": "color", "picture": "button",
          "corner": "corner", "theme": "light or dark"}
_SITE = re.compile(r"(https?)://(\*\.)?(\[[0-9a-f:.]+\]|[^\s/?#:@\[\]*;,'\"]+)(?::(\d{1,5}))?(?:[/?#]\S*)?", re.I)
_HOST = re.compile(r"[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*")


class Wrong(ValueError):
    """Something that can't be saved, in words for the administrator."""
    def __init__(self, text: str, field: str):
        super().__init__(text)
        self.field = field


# What can be typed in

def _lines(typed) -> list[str]:
    lines = typed.splitlines() if isinstance(typed, str) else typed
    return [line.strip() for line in lines if line.strip()]


def _site(line: str) -> str:
    found = _SITE.fullmatch(line)
    if found:
        scheme, wild, host, port = found.groups()
        try:
            host = f"[{ipaddress.IPv6Address(host[1:-1])}]" if host.startswith("[") else idna.encode(host, uts46=True).decode() if not host.isascii() else host.lower()
            if (host.startswith("[") or _HOST.fullmatch(host)) and int(port or 1) in range(1, 65536):
                return f"{scheme.lower()}://{wild or ''}{host}{':' + port if port else ''}"
        except ValueError:
            pass
    raise Wrong(f"“{line}” can't be used as a site. Enter one address per line that begins with https://, for example https://portal.example.org.", "sites")


def sites(typed) -> list[str]:
    """Addresses of websites as browsers compare them: without a page. Typed one per line."""
    return list(dict.fromkeys(_site(line) for line in _lines(typed)))


def networks(typed) -> list[str]:
    found = []
    for text in (typed.replace(",", " ").split() if isinstance(typed, str) else typed):
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError:
            raise Wrong(f"“{text}” is no network. Enter IP addresses or networks, for example 10.20.0.0/16.", "networks") from None
        if network.prefixlen == 0:
            raise Wrong(f"“{text}” is every address there is. If you want that, choose “From anywhere”.", "networks")
        single = network.num_addresses == 1 and network.network_address
        found.append(str(getattr(single, "ipv4_mapped", None) or single) if single else str(network))
    return list(dict.fromkeys(found))


def _number(field: str, typed) -> int:
    text = str(typed).strip()
    if not re.fullmatch(r"\d{1,9}", text) or not 1 <= int(text) <= LARGEST[field]:
        raise Wrong(f"Enter a whole number from 1 to {LARGEST[field]:,}.", field)
    return int(text)


def _datasets(typed, known: dict, who: str) -> list[int]:
    try:
        chosen = [known[int(one)] for one in dict.fromkeys(typed)]
    except (KeyError, ValueError):
        raise Wrong("One of the datasets isn't there any more. Choose again.", "datasets") from None
    closed = [d.name for d in chosen if who == "anyone" and not is_open(d)]
    if closed:
        raise Wrong(f"Without sign-in, a widget can only search datasets that are open to everyone. Not open: {', '.join(closed)}.", "datasets")
    return [d.id for d in chosen]


def _clean(typed: dict, known: dict) -> dict:
    values = {}
    for field, longest in LENGTHS.items():
        values[field] = "\n".join(line.rstrip() for line in str(typed[field]).strip().splitlines())
        if len(values[field]) > longest:
            raise Wrong(f"This can have up to {longest} letters.", field)
        if not values[field] and field != "greeting":
            raise Wrong(f"Enter a {field}.", field)
    values["questions"] = _lines(typed["questions"])
    if len(values["questions"]) > 3 or any(len(q) > 200 for q in values["questions"]):
        raise Wrong("Enter up to three questions, each with up to 200 letters.", "questions")
    for field, choices in CHOICES.items():
        if (chosen := str(typed[field])) not in choices:
            raise Wrong("Choose one of the possibilities.", field)
        values[field] = chosen
    values["color"] = str(typed["color"]).strip().lower()
    if not re.fullmatch(r"#[0-9a-f]{6}", values["color"]):
        raise Wrong("Enter a color like #0b6477.", "color")
    return values | {field: _number(field, typed[field]) for field in LARGEST} | {
        "sites": sites(typed["sites"]), "networks": networks(typed["networks"]), "datasets": _datasets(typed["datasets"], known, values["who"])}


DARK_TEXT, LIGHT_TEXT = "#0b0b0b", "#ffffff"


def text_on(color: str) -> str:
    """Black or white, whichever can be read better on it. static/widgets.js does the same for the preview."""
    parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in parts)
    return DARK_TEXT if .2126 * red + .7152 * green + .0722 * blue > .18 else LIGHT_TEXT


# In the database

async def all_of(store) -> list[Widget]:
    async with store.session_factory() as db:
        return list((await db.execute(select(Widget).order_by(Widget.name, Widget.id))).scalars())


async def get(store, widget_id: int) -> Widget | None:
    async with store.session_factory() as db:
        return await db.get(Widget, widget_id)


async def by_slug(store, slug: str) -> Widget | None:
    async with store.session_factory() as db:
        return (await db.execute(select(Widget).where(Widget.slug == slug))).scalar_one_or_none()


async def _ready(store, widget, known: dict) -> None:
    """What a widget needs before anybody can use it."""
    if not address.address():
        raise Wrong("Enter the address for widgets first. It is on the page with all widgets.", "address")
    if not any(known[i].active for i in widget["datasets"] if i in known):
        raise Wrong("Choose at least one dataset that is on.", "datasets")
    if widget["who"] == "signed" and not await sso.services(store, "on"):
        raise Wrong("Nobody can sign in yet. Set up a sign-in service under Settings → Single sign-on first.", "who")
    if widget["who"] == "anyone":
        _datasets(widget["datasets"], known, "anyone")
        if widget["from_where"] == "listed" and not widget["networks"]:
            raise Wrong("Enter at least one network, or choose “From anywhere”.", "networks")
    if not widget["sites"]:
        raise Wrong("Enter at least one site that may show it.", "sites")


def _slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name.lower().replace("ß", "ss")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:60].strip("-") or "chat"


async def _add(store, values: dict) -> Widget:
    wanted = _slug(values["name"])
    for number in range(1, 10_000):
        slug = wanted if number == 1 else f"{wanted}-{number}"
        if slug in RESERVED:
            continue
        try:
            async with store.session_factory() as db:
                db.add(widget := Widget(slug=slug, **values))
                await db.commit()
                await db.refresh(widget)
                return widget
        except IntegrityError:
            pass  # taken
    raise Wrong("There are too many widgets with this name.", "name")


async def _known(store) -> dict:
    return {d.id: d for d in await store.list_datasets(active_only=False)}


def _shown(field: str, value, known: dict) -> str:
    if field in ("datasets", "networks", "sites"):
        return ", ".join(known[i].name if field == "datasets" else i for i in value) or "none"
    return {"signed": "people who sign in", "anyone": "anyone", "listed": "only listed networks", "anywhere": "anywhere"}[value]


async def _existing(store, widget_id: int) -> Widget:
    if (widget := await get(store, widget_id)) is None:
        raise LookupError("This widget was deleted.")
    return widget


async def _change(store, widget_id: int, values: dict) -> Widget:
    async with store.session_factory() as db:
        widget = await db.get(Widget, widget_id)
        if widget is None:
            raise LookupError("This widget was deleted.")
        for field, value in values.items():
            setattr(widget, field, value)
        await db.commit()
        await db.refresh(widget)
        return widget


async def save(store, who: str, widget_id: int | None, typed: dict) -> Widget:
    """Add a widget, or change one. ``typed`` has every field of BLANK, as a form sends it."""
    before, known = await _existing(store, widget_id) if widget_id else None, await _known(store)
    values = _clean(typed, known)
    if before is None:
        widget = await _add(store, values)
        await sso.record(store, who, f'Added the widget "{widget.name}"', "change")
        return widget
    if before.on:
        await _ready(store, values, known)
    changed = [field for field in CALLED if getattr(before, field) != values[field]]
    widget = await _change(store, widget_id, values)
    if changed:
        about = [f"{CALLED[f]} ({_shown(f, values[f], known)})" if f in ("who", "datasets", "from_where", "networks", "sites") else CALLED[f] for f in changed]
        await sso.record(store, who, f'Changed the widget "{widget.name}": {", ".join(about)}', "change")
    return widget


async def switch(store, who: str, widget_id: int, on: bool) -> Widget:
    before = await _existing(store, widget_id)
    if on:
        await _ready(store, {field: getattr(before, field) for field in BLANK}, await _known(store))
    widget = await _change(store, widget_id, {"on": on})
    if before.on != on:
        await sso.record(store, who, f'Switched the widget "{widget.name}" {"on" if on else "off"}', "change")
    return widget


async def remove(store, who: str, widget_id: int) -> None:
    widget = await _existing(store, widget_id)
    async with store.session_factory() as db:
        await db.execute(delete(WidgetQuestion).where(WidgetQuestion.widget_id == widget_id))
        await db.execute(delete(Widget).where(Widget.id == widget_id))
        await db.commit()
    await sso.record(store, who, f'Deleted the widget "{widget.name}"', "change")
