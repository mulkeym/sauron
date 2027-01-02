"""Who is asking in a chat, and what they may see there."""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.datasets.access import reads, sees
from src.datasets.everyone import OPEN, with_open
from src.sso import sessions, sign_in, store as sso
from src.sso.sessions import CHAT
from src.widgets import visitors

SESSION = "x-sauron-chat"  # the header with the session
_TAB = re.compile(r"[A-Za-z0-9-]{8,64}")


@dataclass(frozen=True)
class Asking:
    name: str  # empty for a visitor
    key: str  # tells people apart when their questions are counted
    groups: list[str]
    until: int = 0  # the end of the session


class Refused(Exception):
    """``kind`` is for the page, ``text`` for the person."""
    def __init__(self, status: int, kind: str, text: str, **more):
        super().__init__(text)
        self.status, self.said = status, {"kind": kind, "text": text, **more}


def check_network(request, widget) -> None:
    if widget.who == "anyone" and widget.from_where == "listed" and not visitors.inside(visitors.address_of(request), widget.networks):
        raise Refused(403, "elsewhere", "This chat opens only from certain networks, and you are outside of them.")


async def _sees_something(store, widget, groups) -> bool:
    chosen = {d.id: d for d in await store.list_datasets(active_only=True) if d.id in widget.datasets}
    return any(reads(d, groups) for d in chosen.values()) or any(d.dataset_id in chosen and sees(d, groups) for d in await store.list_documents(groups))


async def asking(request, store, widget, tab: str = "") -> Asking:
    """The person, with their rights as they are now."""
    check_network(request, widget)
    if widget.who == "anyone":
        if not await _sees_something(store, widget, [OPEN]):
            raise Refused(403, "no_access", "This chat has no documents to answer from right now.")
        return Asking("", f"{visitors.address_of(request)} {tab if _TAB.fullmatch(tab) else ''}", [OPEN])
    person = await sessions.person(store, CHAT, request.headers.get(SESSION, ""))
    if person is None:
        raise Refused(401, "signed_out", "You are signed out. Sign in again to go on.")
    groups = await with_open(store, person.groups)
    if not await _sees_something(store, widget, groups):
        service = await sso.service(store, person.service_id)
        came = sign_in.Outcome("nothing", service, person.name, list(person.company_groups), person.state)
        raise Refused(403, "no_access", "Your sign-in worked, but none of your groups leads to the documents of this chat.", name=person.name, note=sign_in.for_the_administrator(came))
    return Asking(person.name, f"{person.service_id} {person.subject or person.name}", groups, person.expires_at)
