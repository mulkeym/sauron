"""Settings → Branding: an organization's own name and picture."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError

from src import branding

router = APIRouter()
PAGE = "/admin/settings/branding"


def context(typed: dict | None = None, problems: dict | None = None, saved: bool = False) -> dict:
    from src.admin.settings_catalog import configured_values
    now = configured_values()
    return {"typed": typed or {name: now[name] for name in ("brand_name", "brand_line")}, "problems": problems or {}, "saved": saved,
            "own_name": branding.OWN, "part": branding.part(),
            "whole": f"/admin/api/settings/branding/whole?v={branding.version()}" if branding.version() else ""}


@router.get("/api/settings/branding")
async def back_to_the_page():
    """After a mistake, the browser is at the address of the form."""
    return RedirectResponse(PAGE, 303)


@router.get("/api/settings/branding/whole")
async def whole_picture():
    """To choose another part of it. Only administrators get it, because they may have cut off something on purpose."""
    if not (kept := await asyncio.to_thread(branding.whole)):
        raise HTTPException(404)
    return Response(kept[0], media_type=kept[1], headers={"Cache-Control": "private, no-cache"})


@router.post("/api/settings/branding")
async def save_branding(request: Request):
    from src.admin import routes  # it includes this router
    from src.admin.settings_catalog import apply_live, persist_settings, prepare_update
    from src.config import settings
    form = await request.form()
    typed, problems, values, picture = {name: str(form.get(name) or "").strip() for name in ("brand_name", "brand_line")}, {}, {}, None
    part = branding.part_of(str(form.get("part") or ""))
    try:
        values = prepare_update(typed)
    except ValidationError as error:
        problems = {str(e["loc"][0]): str(e.get("ctx", {}).get("error") or e["msg"]) for e in error.errors()}
    chosen = form.get("picture")
    if getattr(chosen, "filename", ""):
        try:
            picture = await asyncio.to_thread(branding.opened, await chosen.read(branding.LARGEST + 1))
        except branding.Unusable as problem:
            problems["picture"] = str(problem)
    if problems:
        if picture:
            problems["picture"] = "Choose the picture again. Nothing was saved yet."
        return routes.templates.TemplateResponse(request, "settings_branding.html",
                                                 {"settings": settings, "active": "branding"} | context(typed, problems), status_code=422)
    if picture or form.get("picture_back") == "true":
        await asyncio.to_thread(branding.keep, picture, part)
    elif part:
        await asyncio.to_thread(branding.show_part, part)
    persist_settings(values)
    apply_live(values)
    return RedirectResponse(PAGE + "?saved=1", 303)
