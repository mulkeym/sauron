"""Signing in to the control panel: with a company account at a service, or with the emergency account."""
from __future__ import annotations

import logging
import secrets
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.auth import emergency
from src.config import settings
from src.sso import sessions, sign_in, store as sso
from src.sso.oidc import Problem
from src.sso.sessions import EMERGENCY, PANEL

logger = logging.getLogger(__name__)
router = APIRouter()
SESSION = "sauron_session"
BROWSER = "sauron_sign_in"  # shows that the one who comes back from a service is the one who went there
SERVICE = "sauron_service"  # the service used last, to go there again without asking


def _admin():
    from src.admin import routes  # it includes this router
    return routes


async def person_here(connection) -> sessions.Person | None:
    """Who is signed in, if they may be in the control panel."""
    token = connection.cookies.get(SESSION, "")
    person = await sessions.person(_admin().get_metadata_store(), PANEL, token) if token else None
    return person if person and person.panel else None


async def _services(store) -> list[sso.Service]:
    try:
        return await sso.services(store, "on")
    except Exception:  # The emergency account has to stay reachable.
        logger.exception("The sign-in services could not be read")
        return []


def _finished(response, **headers):
    # Not "no-referrer": browsers then send no usable Origin with the form for the password. Other sites get nothing with this one either.
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "same-origin"} | headers)
    return response


def _page(request: Request, name: str, status: int = 200, headers: dict | None = None, **context) -> HTMLResponse:
    return _finished(_admin().templates.TemplateResponse(request, name, context, status_code=status), **(headers or {}))


def _to(address: str) -> RedirectResponse:
    return _finished(RedirectResponse(address, 302))


def _keep(response, name: str, value: str, seconds: int, encrypted: bool) -> None:
    response.set_cookie(name, value, max_age=seconds, httponly=True, samesite="lax", secure=encrypted, path="/")


def _forget(response, *names: str) -> None:
    for name in names:
        response.delete_cookie(name, path="/", httponly=True, samesite="lax")


def _encrypted(request: Request) -> bool:
    """Behind a proxy that encrypts, only the browser and the saved address know that it does."""
    return any(address.startswith("https:") for address in (str(request.url), request.headers.get("origin", "")))


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "", out: str = "", choose: str = ""):
    services, next = await _services(_admin().get_metadata_store()), sign_in.safe_next(PANEL, next)
    last = request.cookies.get(SERVICE, "")
    if not choose and any(str(s.id) == last for s in services):
        return _to(f"/admin/sign-in/{last}?{urlencode({'next': next})}")
    return _page(request, "login.html", services=services, next=next, out=bool(out), emergency=settings.emergency_account, password=not services)


@router.get("/emergency", response_class=HTMLResponse)
async def emergency_page(request: Request, next: str = ""):
    if not settings.emergency_account:
        return _switched_off(request)
    return _page(request, "login.html", services=[], next=sign_in.safe_next(PANEL, next), emergency=True, password=True)


def _switched_off(request: Request) -> HTMLResponse:
    return _page(request, "sign_in_message.html", 404, title="The emergency account is switched off",
                 text="Sign in with your company account. If that can't work, a command on the server brings the emergency account back.", ways=[("Sign in", "/admin/login?choose=1")])


@router.post("/login")
@router.post("/emergency")
async def with_a_password(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("")):
    if not settings.emergency_account:
        return _switched_off(request)
    store, where, next = _admin().get_metadata_store(), request.client.host if request.client else "", sign_in.safe_next(PANEL, next)
    checked = emergency.check(username, password, where)
    if checked.ok:
        seconds = 60 * settings.session_minutes
        token = await sessions.start(store, PANEL, name=settings.admin_username, service_id=EMERGENCY, subject="", company_groups=[], seconds=seconds)
        await sso.record(store, settings.admin_username, "Signed in with the emergency account", "in")
        response = _to(next)
        _keep(response, SESSION, token, seconds, _encrypted(request))
        return response
    if checked.looked:
        await sso.record(store, "", f"Wrong password for the emergency account, from {where or 'an unknown address'}", "refused")
    return _page(request, "login.html", 429 if checked.wait else 401, {"Retry-After": str(checked.wait)} if checked.wait else None,
                 services=[], next=next, emergency=True, password=True, wait=_long(checked.wait), wrong=checked.looked, error=True)


def _long(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} seconds" if seconds != 1 else "1 second"
    return f"{-(-seconds // 60)} minutes"


@router.get("/logout")
async def logout(request: Request):
    store = _admin().get_metadata_store()
    person = await person_here(request)
    await sessions.end(store, PANEL, request.cookies.get(SESSION, ""))
    response = _to("/admin/login" + ("?out=1" if person and person.service_id != EMERGENCY else ""))
    _forget(response, SESSION, SERVICE)
    return response


@router.get("/sign-in/{service_id}")
async def to_the_service(request: Request, service_id: int, next: str = "", moved: str = "", again: str = ""):
    store = _admin().get_metadata_store()
    service = await sso.service(store, service_id)
    if service is None or service.state != "on":
        return _problem(request, 404, Problem("This way to sign in isn't available any more."))
    return await depart(request, store, service, next, moved=bool(moved), again=bool(again))


def _wizard(service: sso.Service) -> str:
    return f"/admin/settings/sign-on/{service.id}"


async def depart(request: Request, store, service: sso.Service, next: str, *, purpose: str = "sign-in", moved: bool = False, again: bool = False):
    """Send the browser to the service. It comes back to the saved address, so it has to begin there too."""
    saved = settings.control_panel_address.rstrip("/")
    there, here = urlsplit(saved), urlsplit(str(request.url))
    trying = purpose == "try"
    if saved and not moved and (there.scheme, there.netloc) != (here.scheme, here.netloc):
        return _to(f"{saved}{_wizard(service)}/test?moved=1" if trying else f"{saved}/admin/sign-in/{service.id}?{urlencode({'next': next, 'moved': 1})}")
    browser = request.cookies.get(BROWSER, "")
    browser = browser if len(browser) == 43 else secrets.token_urlsafe(32)  # Several tabs share one.
    try:
        address = await sign_in.start(store, service, PANEL, next, browser, purpose, again)
    except Problem as problem:
        return _to(f"{_wizard(service)}/try?problem=1") if trying else _problem(request, 503, problem, service)
    response = _to(address)
    _keep(response, BROWSER, browser, 60 * sign_in.MINUTES, there.scheme == "https")
    return response


@router.get("/signed-in")
async def back_from_the_service(request: Request):
    store = _admin().get_metadata_store()
    came = await sign_in.arrive(store, PANEL, request.query_params, request.cookies.get(BROWSER, ""))
    if came.trying:
        return _to(f"{_wizard(came.service)}/try" + ("?problem=1" if came.kind == "problem" else ""))
    if came.kind == "problem":
        return _problem(request, 400, came.problem, came.service, came.next)
    if came.kind == "nothing":
        response = _page(request, "no_access.html", 403, came=came, reason=sign_in.for_the_administrator(came), place=sign_in.NAMES[PANEL], again=f"/admin/sign-in/{came.service.id}")
        _forget(response, SERVICE)
        return response
    response, encrypted = _to(came.next), settings.control_panel_address.startswith("https:")
    _keep(response, SESSION, came.token, 60 * settings.session_minutes, encrypted)
    _keep(response, SERVICE, str(came.service.id), 30 * 86400, encrypted)
    return response


def _problem(request: Request, status: int, problem: Problem, service: sso.Service | None = None, next: str = "") -> HTMLResponse:
    ways = [("Sign in again", f"/admin/login?choose=1&next={quote(next)}")]
    if settings.emergency_account:
        ways.append(("Use the emergency account", "/admin/emergency"))
    return _page(request, "sign_in_message.html", status, title=f"Signing in with {service.name} didn't work" if service else "Signing in didn't work",
                 text=str(problem), fix=problem.fix, ways=ways)
