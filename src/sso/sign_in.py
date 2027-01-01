"""The way of a person to a sign-in service and back.

Where they come back to is taken from the settings, never from what a browser sends.
"""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import unquote

from src.branding import brand, branded
from src.config import settings
from src.sso import oidc, sessions, store as sso
from src.sso.groups import gives, groups_in
from src.sso.oidc import Connection, Problem
from src.sso.sessions import CODE_SECONDS, DOCUMENTS, PANEL, WIDGETS

logger = logging.getLogger(__name__)
MINUTES = 10  # to sign in at the service
NAMES = {PANEL: "the control panel", DOCUMENTS: "My documents", WIDGETS: "a chat widget"}
_PAGE = re.compile(r"/admin(/[A-Za-z0-9._~%-]+)*/?(\?[A-Za-z0-9._~%&=+-]*)?")
_NOT_A_PAGE = re.compile(r"/admin/(login|logout|emergency|sign-in|signed-in|api|static)(/|\?|$)")
SAID = {"access_denied": "The service didn't let you in.", "login_required": "You have to sign in there first.",
        "interaction_required": "The service needs something from you. Sign in there first.",
        "unauthorized_client": "The service doesn't know Sauron, or not in this way.", "invalid_scope": "The service doesn't allow what Sauron asks for.",
        "temporarily_unavailable": "The service is busy or being maintained."}


@dataclass
class Outcome:
    kind: str  # in, nothing (no rights), tried, problem
    service: sso.Service | None = None
    name: str = ""
    groups: list[str] = field(default_factory=list)  # of the company
    state: str = "ok"  # why there are no groups: missing, too_many
    token: str = ""
    next: str = ""
    problem: Problem | None = None
    trying: bool = False  # an administrator tries a service


@dataclass(frozen=True)
class Tried:
    """What arrived when an administrator tried a service. Only in memory, for a day."""
    name: str
    subject: str
    fields: dict
    notes: list[str]
    connection: Connection
    at: float


tries: dict[int, Tried] = {}
troubles: dict[int, tuple[datetime, Problem]] = {}  # the last problem of each service, for its administrator


def tried(service_id: int) -> Tried | None:
    found = tries.get(service_id)
    return found if found and time.time() - found.at < 86400 else None


def same(one: Connection, other: Connection) -> bool:
    """Whether trying one of them shows that the other works. The field with the groups is chosen afterwards."""
    def way(c):
        return c.address, c.client_id, c.secret, c.certificate, c.scopes
    return way(one) == way(other)


def return_address(place: str) -> str:
    if place == DOCUMENTS:
        from src.documents_page import links
        return links.address() + "/signed-in"
    if place == WIDGETS:
        from src.widgets import address
        if not address.address():
            raise Problem("The address of chat widgets isn't set.", "An administrator can enter it under Widgets.")
        return address.address() + "/signed-in"
    if not settings.control_panel_address:
        raise Problem("The address of the control panel isn't set.", "An administrator can enter it under Settings → Single sign-on.")
    return settings.control_panel_address.rstrip("/") + "/admin/signed-in"


def safe_next(place: str, text: str) -> str:
    """The page that somebody wanted, if it is one."""
    if place == WIDGETS:
        return text if re.fullmatch(r"[a-z0-9-]{1,100}", text) else ""
    if place != PANEL:
        return ""
    good = len(text) < 2000 and _PAGE.fullmatch(text) and not _NOT_A_PAGE.match(text) and ".." not in unquote(text)
    return text if good and text != "/admin" else "/admin/"


def for_the_administrator(came: Outcome) -> str:
    """What somebody without access can pass on, so that a group of theirs can be mapped."""
    name, groups = came.service.name, came.groups
    if groups:
        return f"Groups at {name}: " + ", ".join(groups[:50]) + (f" and {len(groups) - 50} more" if len(groups) > 50 else "")
    return {"too_many": f"{name} left out my groups, because I am in too many groups. It should only send the groups that matter for {brand}.",
            "missing": f"{name} sent no groups. It has to be told to send them to {brand}."}.get(came.state, f"{name} says that I am in no group.")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def start(store, service: sso.Service, place: str, next: str, browser: str, purpose: str = "sign-in", again: bool = False) -> str:
    """Where to send the browser. ``browser`` is a secret that only this browser has."""
    connection = service.current if purpose == "try" else service.connection
    if connection is None or purpose != "try" and service.state != "on":
        raise Problem(f"Signing in with {service.name} is switched off.")
    try:
        return_to = return_address(place)
        description = await oidc.describe(connection, newest=60)  # Nobody should be sent to a service that is down.
    except Problem as problem:
        _trouble(service, problem)
        raise
    begun = oidc.begin(description, connection, return_to, again)
    await sso.add_begun(store, state_hash=_hash(begun.state), browser_hash=_hash(browser), service_id=service.id, place=place, purpose=purpose,
                        next=safe_next(place, next), return_to=return_to, nonce=begun.nonce, verifier=begun.verifier,
                        expires_at=int(time.time()) + 60 * MINUTES)
    return begun.url


def _trouble(service, problem: Problem) -> None:
    logger.warning("Sign-in with service %s failed: %s", service.id, problem)
    troubles[service.id] = datetime.now(timezone.utc), problem


async def arrive(store, place: str, query, browser: str) -> Outcome:
    """What came of it. ``query`` is what the browser brought back."""
    begun = await sso.take_begun(store, _hash(query["state"])) if query.get("state") else None
    if begun is None:
        return Outcome("problem", problem=Problem("This sign-in was used already, or it took longer than 10 minutes.", "Sign in again."))
    if begun.place != place or not browser or not secrets.compare_digest(begun.browser_hash, _hash(browser)):
        return Outcome("problem", problem=Problem("This sign-in was begun in another browser or window.", "Sign in again here."))
    service = await sso.service(store, begun.service_id)
    trying = begun.purpose == "try"
    connection = service and (service.current if trying else service.connection)
    if connection is None or not trying and service.state != "on":
        return Outcome("problem", service, problem=Problem("This way to sign in was switched off in the meantime."))
    try:
        came = await _finish(connection, begun, query)
    except Problem as problem:
        _trouble(service, problem)
        return Outcome("problem", service, next=begun.next, problem=problem, trying=trying)
    troubles.pop(service.id, None)
    if trying:
        tries[service.id] = Tried(came.name, came.subject, came.fields, came.notes, connection, time.time())
        return Outcome("tried", service, came.name, trying=True)
    return await _let_in(store, place, service, connection, came, begun.next)


async def _finish(connection: Connection, begun, query) -> oidc.Arrived:
    if said := query.get("error"):
        more = query.get("error_description") or ("" if said in SAID else said)
        raise Problem(branded(SAID.get(said, "The service refused the sign-in.")) + (f" It said: {more[:300]}" if more else ""), "Sign in again.")
    if query.get("iss") and query["iss"] != (await oidc.describe(connection)).issuer:
        raise Problem("The answer comes from another service.", "Sign in again.")
    if not query.get("code"):
        raise Problem(f"The service sent nothing that {brand} can use.", "Sign in again.")
    return await oidc.finish(connection, query["code"], begun.return_to, begun.nonce, begun.verifier)


async def _let_in(store, place, service, connection, came: oidc.Arrived, next: str) -> Outcome:
    found = groups_in(came.fields, connection.field)
    await sso.remember(store, service.id, found.groups)
    rights = gives(await sso.matching(store, service.id, found.groups), found.groups)
    # A chat widget can have datasets that are open to everyone. What else somebody may see is decided at each question.
    if place != WIDGETS and not (rights.panel if place == PANEL else rights.groups):
        await sso.record(store, came.name, f"Signed in with {service.name}, but no group opens {NAMES[place]}", "refused")
        return Outcome("nothing", service, came.name, found.groups, found.state)
    token = await sessions.start(store, place, name=came.name, service_id=service.id, subject=came.subject, company_groups=found.groups,
                                 seconds=CODE_SECONDS if place == WIDGETS else 60 * settings.session_minutes, state=found.state)
    await sso.change_service(store, service.id, last_sign_in_at=datetime.now(timezone.utc))
    await sso.record(store, came.name, f"Signed in to {NAMES[place]} with {service.name}", "in")
    return Outcome("in", service, came.name, found.groups, found.state, token, next)
