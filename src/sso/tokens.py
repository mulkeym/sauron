"""Who asks through another program, by the sign-in that it hands on with each question.

What a service said about a sign-in is kept in memory until it ends, under a hash. What the person may read is
worked out at every question, from the mapping as it is then.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass

import jwt

from src.config import settings
from src.sso import oidc, sign_in, store as sso
from src.sso.groups import Found, gives, groups_in
from src.sso.oidc import Connection, Problem

logger = logging.getLogger(__name__)
MOST = 5000       # sign-ins that are kept at once
AGAIN_AFTER = 60  # seconds until a service that didn't tell the groups is asked for them again


@dataclass(frozen=True)
class Asking:
    name: str
    subject: str
    groups: list[str]  # of Sauron
    programs: list[str]
    no_access: str = ""  # what to tell somebody whose groups give nothing


@dataclass(frozen=True)
class _Known:
    service_id: int
    connection: Connection
    name: str
    subject: str
    found: Found
    programs: list[str]
    until: float


_known: dict[str, _Known] = {}
_counting: set[asyncio.Task] = set()  # the event loop doesn't keep a running task alive by itself


def forget() -> None:
    _known.clear()


def is_own(token: str) -> bool:
    """Whether it is one of Sauron's own, which are signed with its secret. No sign-in service may use that method."""
    try:
        return str(jwt.get_unverified_header(token).get("alg")).startswith("HS")
    except (jwt.PyJWTError, UnicodeError, ValueError):
        return False


def _issuer(token: str) -> str | None:
    """Who a token says that it is from, or nothing if it can't be read. Nothing is checked here."""
    try:
        said = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except (jwt.PyJWTError, UnicodeError, ValueError):
        return None
    return said if isinstance(said, str) else ""


async def _service_of(services: list[sso.Service], token: str) -> sso.Service:
    """The service that a token belongs to. No other one gets to see it."""
    if not services:
        raise Problem("No sign-in service is switched on.", "An administrator can do that in Sauron, under Settings → Single sign-on.")
    issuer = _issuer(token)
    if issuer and issuer.startswith("https://sts.windows.net/"):
        raise Problem("Microsoft sent a token of its older kind.", "In Microsoft's settings of the app for Sauron, requestedAccessTokenVersion has to be 2.")
    if len(services) == 1:
        return services[0]
    if issuer is None:
        raise Problem("The sign-in can't be read, so Sauron doesn't know which service to ask about it.",
                      "The administrator of the service can have it send readable access tokens (JWT).")
    unknown = None
    for service in services:
        try:
            if (await oidc.describe(service.connection)).issuer == issuer:
                return service
        except Problem as problem:
            unknown = problem
    raise unknown or Problem("The sign-in comes from another service.")


async def _ask(store, service: sso.Service, token: str) -> _Known:
    connection, now = service.connection, time.time()
    came = await oidc.read_token(connection, token)
    until = min(came.expires_at, now + 60 * settings.session_minutes)
    found = groups_in(came.fields, connection.field)
    if found.state == "missing" and (await oidc.describe(connection)).userinfo:
        try:
            found = groups_in(await oidc.userinfo(connection, token, came.subject), connection.field)
        except oidc.SomebodyElse:
            raise
        except Problem as problem:
            logger.warning("%s didn't tell the groups for a question: %s", service.name, problem)
            until = min(until, now + AGAIN_AFTER)
    await sso.remember(store, service.id, found.groups)
    return _Known(service.id, connection, came.name, came.subject, found, oidc.programs_of(came.fields), until)


async def read(store, token: str) -> Asking:
    """The person of a token. Raises a Problem if it doesn't count."""
    services, name = await sso.services(store, "on"), hashlib.sha256(token.encode()).hexdigest()
    known = _known.get(name)
    service = next((s for s in services if known and s.id == known.service_id and s.connection == known.connection), None)
    if service is None or known.until <= time.time():
        _known.pop(name, None)
        service = await _service_of(services, token)
        try:
            known = await _ask(store, service, token)
        except oidc.OtherProgram as other:
            other.service_id = service.id
            raise
        while len(_known) >= MOST:
            del _known[next(iter(_known))]
        _known[name] = known
    groups = gives(await sso.matching(store, service.id, known.found.groups), known.found.groups).groups
    nothing = "" if groups else sign_in.for_the_administrator(sign_in.Outcome("nothing", service, known.name, known.found.groups, known.found.state))
    return Asking(known.name, known.subject, groups, known.programs, nothing)


# Who already comes with their own sign-in, for the administrator

def count(store, name: str, token: str = "", came: Asking | Problem | None = None) -> None:
    """Note how somebody asked. In the background, because no question should wait for it or fail with it."""
    async def note():
        try:
            if not name or not await sso.services(store, "on"):
                return
            told = came
            if token and told is None:
                try:
                    told = await read(store, token)
                except Problem as problem:
                    told = problem
            if isinstance(told, Asking):
                await sso.saw_question(store, name, told.programs, problem=told.no_access)
            else:
                await sso.saw_question(store, name, None, getattr(told, "programs", ()), f"{told} {told.fix}".strip() if told else "",
                                       getattr(told, "service_id", None))
        except Exception:
            logger.exception("Couldn't note who came with their own sign-in")
    task = asyncio.create_task(note())
    _counting.add(task)
    task.add_done_callback(_counting.discard)


async def counted() -> None:
    """Wait until everything is noted."""
    while _counting:
        await asyncio.gather(*_counting)
