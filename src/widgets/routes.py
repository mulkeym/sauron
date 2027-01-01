"""Everything under /widgets.

No answer depends on a cookie, so no other website can use somebody's sign-in. A chat sends its session in a header,
and who is behind it is worked out at every request.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from src.api.openwebui_stream import HEADERS as STREAMING
from src.api.routes_ingest import get_metadata_store
from src.auth.http import same_origin
from src.config import settings
from src.widgets import address, answers, limits, pages, people, pictures, sign_in_routes, store as widgets, visitors
from src.widgets.people import Refused

ADMIN = Path(__file__).parents[1] / "admin/static"
SCRIPT, ANY_SITE = "text/javascript", {"Access-Control-Allow-Origin": "*", "Cross-Origin-Resource-Policy": "cross-origin"}
FILES = {"page.css": (pages.STATIC, "text/css"), "page.js": (pages.STATIC, SCRIPT), "answer.js": (pages.STATIC, SCRIPT), "look.js": (pages.STATIC, SCRIPT), "window.js": (pages.STATIC, SCRIPT),
         "marked.umd.js": (ADMIN / "vendor", SCRIPT), "purify.min.js": (ADMIN / "vendor", SCRIPT), "eye.svg": (ADMIN, "image/svg+xml"), "eye.png": (ADMIN, "image/png")}
LONGEST_BODY = 2_000_000
TOO_LONG = Refused(413, "long", "This chat has become too long. Start a new one.")


def _own(request: Request) -> None:
    if not same_origin(request.headers.get("origin", ""), address.address()):
        raise Refused(403, "origin", "This request didn't come from the chat itself.")


async def _guard(request: Request):
    """Without an address, there are no widgets. Changes and questions only come from the chat itself."""
    if not address.address():
        raise HTTPException(404)


router = APIRouter(prefix=address.PATH, include_in_schema=False, dependencies=[Depends(_guard)])
checking = APIRouter(prefix=address.PATH, include_in_schema=False)  # also before an address is saved


def _no(refused: Refused) -> JSONResponse:
    return JSONResponse(refused.said, refused.status)


async def _widget(slug: str):
    widget = await widgets.by_slug(get_metadata_store(), slug)
    if widget is None or not widget.on:
        raise Refused(404, "gone", "This chat isn't available any more.")
    return widget


async def _form(request: Request) -> dict:
    """Sent as an ordinary form, because filters in front of websites stop most other things."""
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > LONGEST_BODY:
            raise TOO_LONG
    try:
        return {name: values[-1] for name, values in parse_qs(body.decode(), keep_blank_values=True, max_num_fields=10, errors="strict").items()}
    except ValueError:
        raise Refused(400, "broken", "This request can't be read.") from None


@router.get("/chat.js")
async def script():
    return FileResponse(pages.STATIC / "chat.js", media_type=SCRIPT, headers={**ANY_SITE, "Cache-Control": "public, max-age=300"})


@router.get("/static/{name}")
async def static(name: str):
    if name not in FILES:
        raise HTTPException(404)
    folder, kind = FILES[name]
    # Websites show the eye on their button.
    return FileResponse(folder / name, media_type=kind, headers={"Cache-Control": "no-cache", **(ANY_SITE if name == "eye.svg" else {})})


router.include_router(sign_in_routes.back)  # before the pages with the name of a widget


@router.get("/{slug}")
async def chat(slug: str, request: Request):
    try:
        widget = await _widget(slug)
        people.check_network(request, widget)
    except Refused as refused:
        return pages.not_there() if refused.status == 404 else pages.elsewhere(str(refused))
    return pages.chat(widget)


@router.get("/{slug}/look")
async def look(slug: str, request: Request):
    """What the script of a website needs for the button. Without it, there is none."""
    try:
        widget = await _widget(slug)
        people.check_network(request, widget)
    except Refused as refused:
        return JSONResponse(refused.said, refused.status, headers=ANY_SITE)
    shown = pages.facts(widget)
    return JSONResponse({name: shown[name] for name in ("title", "color", "on_color", "theme")} | {"picture": widget.picture, "corner": widget.corner}, headers=ANY_SITE)


@router.get("/{slug}/me")
async def me(slug: str, request: Request):
    try:
        person = await people.asking(request, get_metadata_store(), await _widget(slug))
    except Refused as refused:
        return _no(refused)
    return {"name": person.name, "until": person.until}


@router.post("/{slug}/ask")
async def ask(slug: str, request: Request):
    store = get_metadata_store()
    try:
        _own(request)
        widget, form = await _widget(slug), await _form(request)
        person = await people.asking(request, store, widget, form.get("tab", ""))
        question = form.get("question", "").strip()
        if not question:
            raise Refused(400, "empty", "Enter a question.")
        if len(question) > settings.widget_longest_question:
            raise Refused(413, "long", f"Your question has {len(question):,} letters. Up to {settings.widget_longest_question:,} are possible.")
        try:
            earlier = answers.history(form.get("chat", ""))
        except ValueError:
            raise Refused(400, "broken", "The earlier messages of this chat can't be read. Start a new one.") from None
        if limits.waiting(widget.id) >= max(1, settings.widget_longest_line):
            raise Refused(503, "busy", limits.BUSY)  # before it is counted
        await limits.count(store, widget, person.key)
    except Refused as refused:
        return _no(refused)
    except limits.Reached as reached:
        return JSONResponse({"kind": "limit", "text": str(reached), "again_at": reached.again_at}, 429)
    return StreamingResponse(answers.stream(widget, person, question, earlier), media_type="text/event-stream", headers=STREAMING)


@router.post("/{slug}/picture")
async def picture(slug: str, request: Request):
    """One diagram of an answer."""
    store = get_metadata_store()
    try:
        _own(request)
        widget, form = await _widget(slug), await _form(request)
        person = await people.asking(request, store, widget)
        if form.get("size") not in ("small", "large"):
            raise Refused(400, "broken", "This request can't be read.")
        found = await pictures.one(store, widget, person.groups, form.get("doc", ""), form.get("figure", ""), form.get("sha", ""), form["size"] == "large")
        if found is None:
            raise Refused(404, "gone", "This picture isn't available any more.")
    except Refused as refused:
        return _no(refused)
    return Response(found, media_type=pictures.MEDIA_TYPE)


router.include_router(sign_in_routes.router)


@checking.get("/check")
async def check(request: Request, key: str = ""):
    """For the button "Check" in the control panel: whether its browser reaches this Sauron here, and whom Sauron takes it for."""
    if not address.checks(key):
        raise HTTPException(404)
    return JSONResponse({"sauron": True, "you": visitors.address_of(request), "proxy": visitors.unlisted_proxy(request), "believes_all": visitors.believes_all()}, headers=ANY_SITE)
