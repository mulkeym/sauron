"""Widgets: the list, the address they share, and the settings of each one with a preview.

Plain forms, so they also work where scripts are off.
"""
from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.admin.my_documents_routes import Wrong as WrongAddress, typed_address
from src.audit import statistics
from src.config import diagram_environment_values, settings
from src.datasets.everyone import is_open
from src.sso import sign_in, store as sso
from src.sso.sessions import WIDGETS
from src.widgets import address, pages, routes as public, store as widgets
from src.widgets.store import BLANK, Wrong

router = APIRouter()
PAGE, API = "/admin/widgets", "/admin/api/widgets"
DONE = {"added": "Added. Nobody can use it until you switch it on.", "saved": "Saved.", "on": "Saved and switched on.", "off": "Switched off. Its websites show no chat now.",
        "deleted": "Deleted.", "gone": "This widget doesn't exist any more."}


def _admin():
    from src.admin import routes  # it includes this router
    return routes


def _store():
    return _admin().get_metadata_store()


def _to(path: str) -> RedirectResponse:
    return RedirectResponse(PAGE + path, 303)


def _render(request: Request, name: str, status: int = 200, **context) -> HTMLResponse:
    return _admin().templates.TemplateResponse(request, name, {"active": "widgets", "page": PAGE, "api": API, "done": DONE.get(request.query_params.get("done", ""), ""), "problem": None,
                                                               "address": address.address(), **context}, status_code=status)


def _who(widget) -> str:
    return "People who sign in" if widget.who == "signed" else "Anyone in your networks" if widget.from_where == "listed" else "Anyone online"


# The list and the address

async def _list(request: Request, status: int = 200, **more) -> HTMLResponse:
    from src.admin.settings_catalog import configured_values
    store = _store()
    names = {d.id: d.name for d in await store.list_datasets(active_only=False)}
    asked = await statistics.per_widget(store)
    rows = [{"id": w.id, "name": w.name, "searches": ", ".join(names[i] for i in w.datasets if i in names) or "Nothing yet", "who": _who(w),
             "sites": [s.removeprefix("https://") for s in w.sites], "asked": asked[w.slug], "on": w.on} for w in await widgets.all_of(store)]
    return _render(request, "widgets.html", status, **{
        "rows": rows, "typed": configured_values()["widgets_address"], "documents": settings.figure_public_base_url, "from_environment": diagram_environment_values().get("widgets_address", ""),
        "return_address": sign_in.return_address(WIDGETS) if address.address() else "", "saved": "saved" in request.query_params, **more})


@router.get("/widgets", response_class=HTMLResponse)
async def list_page(request: Request):
    return await _list(request)


@router.get("/api/widgets/address")
@router.get("/api/widgets")
async def back_to_the_list():
    """After a mistake, the browser is at the address of the form."""
    return _to("")


@router.post("/api/widgets/address")
async def save_address(request: Request):
    from src.admin.settings_catalog import apply_live, persist_settings, prepare_update
    typed = str((await request.form()).get("address") or "")
    try:
        values = prepare_update({"widgets_address": typed_address(typed, address.PATH)})
    except WrongAddress as problem:
        return await _list(request, 422, typed=typed, problem=problem)
    persist_settings(values)
    apply_live(values)
    return _to("?saved=1#address")


@router.post("/api/widgets/check")
async def key_for_a_check():
    """With this key, the administrator's browser asks the address whether it is this Sauron."""
    return {"key": address.new_check()}


# The preview is the page of the real chat, without the means to ask.

@router.get("/widgets/preview", response_class=HTMLResponse)
async def preview():
    return pages.chat(SimpleNamespace(**BLANK, slug="preview"), preview=PAGE + "/preview")


@router.get("/widgets/preview/static/{name}")
async def preview_file(name: str, v: str = ""):
    return await public.static(name, v)


# One widget

async def _one(request: Request, widget=None, status: int = 200, typed: dict | None = None, **more) -> HTMLResponse:
    store = _store()
    files = Counter(d.dataset_id for d in await store.list_documents())
    shown = typed or {name: getattr(widget, name) if widget else value for name, value in BLANK.items()}
    shown = {name: "\n".join(value) if isinstance(value, list) and name != "datasets" else value for name, value in shown.items()}
    return _render(request, "widget.html", status, **{
        "widget": widget, "w": shown, "chosen": {str(i) for i in shown["datasets"]}, "services": [s.name for s in await sso.services(store, "on")], "largest": widgets.LARGEST,
        "datasets": [{"id": str(d.id), "name": d.name, "files": files[d.id], "open": is_open(d), "on": d.active} for d in await store.list_datasets(active_only=False)],
        "asked": (await statistics.per_widget(store))[widget.slug] if widget else 0, "text_colors": (widgets.DARK_TEXT, widgets.LIGHT_TEXT), **more})


@router.get("/widgets/new", response_class=HTMLResponse)
async def new_page(request: Request):
    return await _one(request)


@router.get("/widgets/{widget_id}", response_class=HTMLResponse)
async def widget_page(request: Request, widget_id: int):
    widget = await widgets.get(_store(), widget_id)
    return await _one(request, widget) if widget else _to("?done=gone")


@router.get("/api/widgets/{widget_id}")
async def back_to_the_widget(widget_id: int):
    return _to(f"/{widget_id}")


async def _save(request: Request, widget_id: int | None):
    store, form, who = _store(), await request.form(), request.state.person.name
    before = await widgets.get(store, widget_id) if widget_id else None
    if widget_id and before is None:
        return _to("?done=gone")
    typed = {name: [str(v) for v in form.getlist(name)] if name == "datasets" else str(form.get(name, getattr(before, name, value) if name not in ("questions", "networks", "sites") else ""))
             for name, value in BLANK.items()}
    try:
        widget = await widgets.save(store, who, widget_id, typed)
    except LookupError:
        return _to("?done=gone")
    except Wrong as problem:
        return await _one(request, before, 422, typed, problem=problem)
    if form.get("switch") != "on":
        return _to(f"/{widget.id}?done={'saved' if before else 'added'}")
    try:
        await widgets.switch(store, who, widget.id, True)
    except Wrong as problem:
        return await _one(request, widget, 422, problem=problem, still_off=True)
    return _to(f"/{widget.id}?done=on")


@router.post("/api/widgets")
async def add(request: Request):
    return await _save(request, None)


@router.post("/api/widgets/{widget_id}")
async def change(request: Request, widget_id: int):
    return await _save(request, widget_id)


@router.post("/api/widgets/{widget_id}/{what}")
async def off_or_delete(request: Request, widget_id: int, what: str):
    store, who = _store(), request.state.person.name
    if what not in ("off", "delete"):
        raise HTTPException(404)
    try:
        if what == "delete":
            await widgets.remove(store, who, widget_id)
            return _to("?done=deleted")
        await widgets.switch(store, who, widget_id, False)
    except LookupError:
        return _to("?done=gone")
    return _to(f"/{widget_id}?done=off")
