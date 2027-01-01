"""Who is signed in. The database has a keyed hash of each session, never the session itself.

What somebody may do is worked out at every look, from the mapping as it is then.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from src.config import settings
from src.sso import store as sso
from src.sso.groups import gives

PANEL, DOCUMENTS = "panel", "documents"
WIDGETS, CHAT = "widgets", "chat"  # the code that a sign-in window hands over once, and the session it becomes
CODE_SECONDS = 120
EMERGENCY = 0  # stands for the emergency account where others have a service
KEY = Path("data/session.key")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class Person:
    name: str
    service_id: int
    subject: str
    groups: list[str]  # of Sauron
    panel: bool
    expires_at: int
    company_groups: tuple[str, ...] = ()
    state: str = "ok"  # why there are none: missing, too_many


def _key() -> bytes:
    """Sauron's own secret for sessions. Without the file, everybody has to sign in again."""
    for _ in range(2):
        try:
            if len(key := KEY.read_bytes()) >= 32:
                return key
            KEY.unlink()
        except FileNotFoundError:
            pass
        KEY.parent.mkdir(parents=True, exist_ok=True)
        try:
            with os.fdopen(os.open(KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(secrets.token_bytes(32))
        except FileExistsError:
            pass  # made at the same moment by another request
    return KEY.read_bytes()


def keyed(place: str, token: str) -> str:
    """What the database has instead of a token or a name."""
    return hmac.new(_key(), f"sauron-session-v1:{place}:{token}".encode(), hashlib.sha256).hexdigest()


async def start(store, place: str, *, name: str, service_id: int, subject: str, company_groups: list[str], seconds: int,
                state: str = "ok") -> str:
    token = secrets.token_urlsafe(32)
    await sso.add_signed_in(store, token_hash=keyed(place, token), place=place, name=name, service_id=service_id, subject=subject,
                            company_groups=company_groups, state=state, expires_at=int(time.time()) + seconds)
    return token


async def person(store, place: str, token: str) -> Person | None:
    if not _TOKEN.fullmatch(token):
        return None
    row = await sso.signed_in(store, keyed(place, token))
    if row is None:
        return None
    if row.service_id == EMERGENCY:
        return Person(row.name, EMERGENCY, "", [], True, row.expires_at) if settings.emergency_account and place == PANEL else None
    service = await sso.service(store, row.service_id)
    if service is None or service.state != "on":
        return None
    mine = list(row.company_groups or [])
    rights = gives(await sso.matching(store, row.service_id, mine), mine)
    return Person(row.name, row.service_id, row.subject, rights.groups, rights.panel, row.expires_at, tuple(mine), row.state or "ok")


async def exchange(store, code: str) -> str | None:
    """The session of a chat for the code that its sign-in window got. A second time there is none."""
    if not _TOKEN.fullmatch(code):
        return None
    token = secrets.token_urlsafe(32)
    done = await sso.exchange_signed_in(store, keyed(WIDGETS, code), place=WIDGETS, new_hash=keyed(CHAT, token), new_place=CHAT,
                                        expires_at=int(time.time()) + 60 * settings.session_minutes)
    return token if done else None


async def end(store, place: str, token: str) -> None:
    if _TOKEN.fullmatch(token):
        await sso.end_signed_in(store, token_hash=keyed(place, token))
