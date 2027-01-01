"""Links that open the page once, and the sessions they become.

Neither is stored: the database has their keyed hashes. A new signing secret ends them all.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass

from src.config import settings
from src.datasets.everyone import with_open
from src.figures import links as figure_links

PATH = "/my-documents"
LINK_SECONDS = 600
SESSION_SECONDS = 3600
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_LINK = re.compile(r"https?://[^\s()<>\[\]\"']*" + re.escape(PATH) + r"/open/[A-Za-z0-9_-]+")


@dataclass
class Person:
    username: str
    groups: list[str]
    expires_at: int
    service: str = ""  # where they signed in, if they didn't come with a link


def enabled() -> bool:
    """It has the address and the secret of the picture links."""
    return figure_links.enabled()


def address() -> str:
    return settings.figure_public_base_url.rstrip("/") + PATH


def front() -> str:
    """Where other pages of Sauron lead to it. Empty while it can't be reached."""
    return address() + "/" if enabled() else ""


def _hash(kind: str, token: str) -> str:
    return hmac.new(settings.figure_link_signing_secret.encode(), f"sauron-my-documents-v1:{kind}:{token}".encode(),
                    hashlib.sha256).hexdigest()


async def new_link(store, username: str, groups: list[str]) -> str:
    token, now = secrets.token_urlsafe(32), int(time.time())
    await store.add_page_access(_hash("link", token), username, list(groups), now + LINK_SECONDS, now)
    return f"{address()}/open/{token}"


async def exists(store, token: str) -> bool:
    return await _get(store, "link", token) is not None


async def redeem(store, token: str) -> str | None:
    """The session that this link opens. A second time there is none."""
    if not enabled() or not _TOKEN.fullmatch(token):
        return None
    session, now = secrets.token_urlsafe(32), int(time.time())
    opened = await store.exchange_page_access(_hash("link", token), _hash("session", session), now + SESSION_SECONDS, now)
    return session if opened else None


async def person(store, session: str) -> Person | None:
    row = await _get(store, "session", session)
    return Person(row.username, await with_open(store, row.groups), row.expires_at) if row else None


async def _get(store, kind, token):
    if not enabled() or not _TOKEN.fullmatch(token):
        return None
    return await store.get_page_access(_hash(kind, token), int(time.time()))


HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    # Not "no-referrer": browsers then send no Origin with the form that opens the page.
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
}


def private(send):
    """Every answer of the page has these headers, also those that no route gave."""
    async def with_headers(message):
        if message["type"] == "http.response.start":
            own = {name.lower().encode() for name in HEADERS}
            message = {**message, "headers": [(k, v) for k, v in message.get("headers", []) if k.lower() not in own]
                       + [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]}
        await send(message)
    return with_headers


def without_links(text: str) -> str:
    """For a chat's history: a model has no use for them."""
    return _LINK.sub("link removed", text)
