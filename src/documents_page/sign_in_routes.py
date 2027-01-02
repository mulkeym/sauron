"""Signing in to "My documents" with a company account, for people who don't come with a link from Open WebUI."""
from __future__ import annotations

import html
import secrets
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from src.branding import brand, branded, dressed
from src.config import settings
from src.datasets.everyone import with_open
from src.documents_page import links
from src.sso import sessions, sign_in, store as sso
from src.sso.oidc import Problem
from src.sso.sessions import DOCUMENTS

COOKIE = "sauron_my_documents"
BROWSER = "sauron_my_documents_sign_in"  # shows that the one who comes back from a service is the one who went there
SERVICE = "sauron_my_documents_service"  # the service used last, to go there again without asking
MESSAGE = Path(__file__).parent / "static/message.html"
FROM_OPEN_WEBUI = ("Write <b>my documents</b> to Sauron in Open WebUI. It answers with a link that opens this page for an hour.")

router = APIRouter()


def _store():
    from src.documents_page import routes  # it includes this router
    return routes.get_metadata_store()


def message(title: str, text: str, status: int = 200, button: str = "") -> HTMLResponse:
    page = Template(dressed(MESSAGE.read_text()))
    return HTMLResponse(page.substitute(base=urlsplit(links.address()).path, title=title, text=text, button=button), status)


def ways(*buttons: tuple[str, str]) -> str:
    """Buttons that lead to pages below this one."""
    return '<div class="ways">' + "".join(
        f'<a class="btn{"" if i else " main"}" href="{html.escape(links.address() + address)}">{html.escape(label)}</a>'
        for i, (label, address) in enumerate(buttons)) + "</div>"


def keep(response, name: str, value: str, seconds: int, samesite: str = "lax") -> None:
    site = urlsplit(links.address())
    response.set_cookie(name, value, max_age=seconds, path=site.path, secure=site.scheme == "https", httponly=True, samesite=samesite)


def forget(response, *names: str) -> None:
    for name in names:
        response.delete_cookie(name, path=urlsplit(links.address()).path, httponly=True, samesite="lax")


async def person(request: Request) -> links.Person | None:
    """Who has this page open: with a link from Open WebUI, or signed in at a service."""
    store, token = _store(), request.cookies.get(COOKIE, "")
    if there := await links.person(store, token):
        return there
    if (there := await sessions.person(store, DOCUMENTS, token)) and there.groups:
        service = await sso.service(store, there.service_id)
        return links.Person(there.name, await with_open(store, there.groups), there.expires_at, service.name if service else "")
    return None


async def nobody(request: Request):
    """The page for people without a session."""
    services = await sso.services(_store(), "on")
    if not services:
        return message("Open this page from Open WebUI", branded(FROM_OPEN_WEBUI), 401)
    last = request.cookies.get(SERVICE, "")
    if not request.query_params.get("choose") and any(str(s.id) == last for s in services):
        return RedirectResponse(f"{links.address()}/sign-in/{last}", 303)
    out = request.query_params.get("out")
    text = ("You are signed out here. You may still be signed in elsewhere with your company account, so close the browser on a shared computer."
            if out else f"Look after the files that {brand} answers from.")
    return message("My documents", text, 401, ways(*((f"Sign in with {s.name}", f"/sign-in/{s.id}") for s in services))
                   + f'<p class="under">Or without signing in: {FROM_OPEN_WEBUI[0].lower() + branded(FROM_OPEN_WEBUI[1:])}</p>')


@router.get("/sign-in/{service_id}")
async def to_the_service(request: Request, service_id: int, again: str = ""):
    store = _store()
    service = await sso.service(store, service_id)
    if service is None or service.state != "on":
        return _problem(404, Problem("This way to sign in isn't available any more."))
    browser = request.cookies.get(BROWSER, "")
    browser = browser if len(browser) == 43 else secrets.token_urlsafe(32)  # Several tabs share one.
    try:
        address = await sign_in.start(store, service, DOCUMENTS, "", browser, again=bool(again))
    except Problem as problem:
        return _problem(503, problem, service)
    response = RedirectResponse(address, 303)
    keep(response, BROWSER, browser, 60 * sign_in.MINUTES)
    return response


@router.get("/signed-in")
async def back_from_the_service(request: Request):
    came = await sign_in.arrive(_store(), DOCUMENTS, request.query_params, request.cookies.get(BROWSER, ""))
    if came.kind == "problem":
        return _problem(400, came.problem, came.service)
    if came.kind == "nothing":
        response = message(
            "You're signed in, but have no access yet", f"Your sign-in as <b>{html.escape(came.name)}</b> worked. None of your groups leads to documents in {brand}.", 403,
            f'<div class="note"><b>Send this to your administrator</b><br>{html.escape(sign_in.for_the_administrator(came))}</div>'
            + ways(("Try again", f"/sign-in/{came.service.id}"), ("Use another account", f"/sign-in/{came.service.id}?again=1")))
        forget(response, SERVICE)
        return response
    response = RedirectResponse(links.address() + "/", 303)
    keep(response, COOKIE, came.token, 60 * settings.session_minutes)
    keep(response, SERVICE, str(came.service.id), 30 * 86400)
    return response


@router.post("/sign-out")
async def sign_out(request: Request):
    await sessions.end(_store(), DOCUMENTS, request.cookies.get(COOKIE, ""))
    response = JSONResponse({})
    forget(response, COOKIE, SERVICE)
    return response


def _problem(status: int, problem: Problem, service: sso.Service | None = None) -> HTMLResponse:
    return message(html.escape(f"Signing in with {service.name} didn't work" if service else "Signing in didn't work"),
                   html.escape(" ".join(filter(None, (str(problem), problem.fix)))), status, ways(("Sign in again", "/?choose=1")))
