"""Signing in to a chat.

Sign-in services can't be shown in a frame, and browsers keep what belongs to a frame apart. So the chat opens a small window
that goes to the service and comes back with a code. It hands the code only to a page of Sauron, which gets a session for it once.
"""
from __future__ import annotations

import html
import secrets
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from src.api.routes_ingest import get_metadata_store
from src.auth.http import same_origin
from src.sso import sessions, sign_in, store as sso
from src.sso.oidc import Problem
from src.sso.sessions import CHAT, WIDGETS
from src.widgets import address, pages, store as widgets
from src.widgets.people import SESSION

BROWSER = "sauron_widgets_sign_in"  # shows that the one who comes back from a service is the one who went there
router, back = APIRouter(), APIRouter()


async def _widget(slug: str):
    widget = await widgets.by_slug(get_metadata_store(), slug)
    return widget if widget and widget.on and widget.who == "signed" else None


def _problem(status: int, problem: Problem, slug: str = "", service: sso.Service | None = None):
    text = html.escape(" ".join(filter(None, (str(problem), problem.fix))))
    return pages.message(f"Signing in with {service.name} didn't work" if service else "Signing in didn't work",
                         text if slug else text + " Close this window, and choose “Sign in to ask” in the chat.", status, pages.ways(("Try again", f"/{slug}/sign-in")) if slug else "")


@router.get("/{slug}/sign-in")
async def choose_a_service(slug: str, again: str = ""):
    if await _widget(slug) is None:
        return pages.not_there()
    services, more = await sso.services(get_metadata_store(), "on"), "?again=1" if again else ""
    if not services:
        return pages.message("Nobody can sign in right now", "The sign-in for this chat is switched off. Ask the people who run this website.", 404)
    if len(services) == 1:
        return RedirectResponse(f"{address.address()}/{slug}/sign-in/{services[0].id}{more}", 303)
    return pages.message("Sign in to ask", "Choose where you have your account.", button=pages.ways(*((f"Sign in with {s.name}", f"/{slug}/sign-in/{s.id}{more}") for s in services)))


@router.get("/{slug}/sign-in/{service_id}")
async def to_the_service(slug: str, service_id: int, request: Request, again: str = ""):
    store = get_metadata_store()
    if await _widget(slug) is None:
        return pages.not_there()
    service = await sso.service(store, service_id)
    if service is None or service.state != "on":
        return _problem(404, Problem("This way to sign in isn't available any more."), slug)
    browser = request.cookies.get(BROWSER, "")
    browser = browser if len(browser) == 43 else secrets.token_urlsafe(32)  # Several windows share one.
    try:
        there = await sign_in.start(store, service, WIDGETS, slug, browser, again=bool(again))
    except Problem as problem:
        return _problem(503, problem, slug, service)
    response, here = RedirectResponse(there, 303), urlsplit(address.address())
    response.set_cookie(BROWSER, browser, max_age=60 * sign_in.MINUTES, path=here.path, secure=here.scheme == "https", httponly=True, samesite="lax")
    return response


@back.get("/signed-in")
async def back_from_the_service(request: Request):
    came = await sign_in.arrive(get_metadata_store(), WIDGETS, request.query_params, request.cookies.get(BROWSER, ""))
    if came.kind == "problem":
        return _problem(400, came.problem, came.next, came.service)
    return pages.message("You are signed in", "This window hands your sign-in to the chat.",
                         about=f'data-slug="{html.escape(came.next)}" data-code="{came.token}"')


def _own(request: Request) -> bool:
    return same_origin(request.headers.get("origin", ""), address.address())


@router.post("/{slug}/session")
async def session(slug: str, request: Request):
    store = get_metadata_store()
    if not _own(request):
        return JSONResponse({"kind": "origin", "text": "This request didn't come from the chat itself."}, 403)
    code = parse_qs((await request.body())[:1000].decode("ascii", "replace")).get("code", [""])[0]
    token = await sessions.exchange(store, code)
    person = token and await sessions.person(store, CHAT, token)
    if not person:
        return JSONResponse({"kind": "signed_out", "text": "This sign-in took too long or was used already. Sign in again."}, 401)
    return {"session": token, "name": person.name, "until": person.expires_at}


@router.post("/{slug}/sign-out")
async def sign_out(slug: str, request: Request):
    if not _own(request):
        return JSONResponse({"kind": "origin", "text": "This request didn't come from the chat itself."}, 403)
    await sessions.end(get_metadata_store(), CHAT, request.headers.get(SESSION, ""))
    return {}
