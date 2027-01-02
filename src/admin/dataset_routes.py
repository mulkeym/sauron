"""Pages to manage datasets: who can use one, whether it is on, and its documents."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from src.admin import my_documents_routes
from src.datasets import service
from src.datasets.everyone import OPEN, is_open, without_open
from src.datasets.service import DatasetError, Outdated, clean_groups, reading_groups, version
from src.widgets import store as widgets

router = APIRouter()
logger = logging.getLogger(__name__)

DONE = {
    "created": "Dataset created. Choose who can use it, then add documents.",
    "saved": "Saved.",
    "access": "Saved who can use the document.",
    "moved": "Document moved.",
}


def _admin():
    # Imported when needed: src.admin.routes includes this router.
    from src.admin import routes
    return routes


def _stores():
    admin = _admin()
    return admin.get_metadata_store(), admin.get_vector_store(), admin.get_schema_registry()


def _render(request, name, **context):
    return _admin().templates.TemplateResponse(request, name, context)


def _go_to(dataset_id: int, done: str) -> HTMLResponse:
    """htmx opens this address in place of the current page."""
    return HTMLResponse("", headers={"HX-Redirect": f"/admin/datasets/{dataset_id}?done={done}"})


async def _run(change):
    """Await a change, and turn what goes wrong into something to show."""
    try:
        return await change
    except Outdated as error:
        raise HTTPException(409, str(error)) from None
    except DatasetError as error:
        raise HTTPException(422, str(error)) from None
    except LookupError as error:
        raise HTTPException(404, str(error)) from None
    except Exception:
        logger.exception("Changing who can use documents did not finish")
        raise HTTPException(503, "The change did not finish, so some people may not see these documents "
                                 "right now. Save again to complete it.") from None


async def _found(value, what):
    result = await value
    if result is None:
        raise HTTPException(404, f"{what} not found")
    return result


def _chosen(form, present, field="groups") -> list[str]:
    try:
        return clean_groups(form.getlist(field), present or [])
    except DatasetError as error:
        raise HTTPException(422, str(error)) from None


async def _group_options(store, *in_use) -> list[dict]:
    """Every group to offer: Sauron's list, and any other that is in use here."""
    known = {g.name: g.display_name for g in await store.list_acl_groups()}
    names = set(known).union(*in_use) - {OPEN}
    return [{"name": n, "label": known.get(n) or n, "known": n in known} for n in sorted(names, key=str.casefold)]


@router.get("/datasets", response_class=HTMLResponse)
async def datasets_page(request: Request):
    redirect = _admin()._require_login(request)
    if redirect:
        return redirect
    store, _, _ = _stores()
    docs = await store.list_documents()
    datasets = await store.list_datasets(active_only=False)
    return _render(request, "datasets.html", datasets=datasets, my_documents=my_documents_routes.shown(),
                   doc_count={ds.id: sum(d.dataset_id == ds.id for d in docs) for ds in datasets})


@router.get("/datasets/{dataset_id}", response_class=HTMLResponse)
async def dataset_page(request: Request, dataset_id: int, done: str = ""):
    redirect = _admin()._require_login(request)
    if redirect:
        return redirect
    store, _, _ = _stores()
    dataset = await _found(store.get_dataset(dataset_id), "Dataset")
    docs = sorted((d for d in await store.list_documents() if d.dataset_id == dataset_id),
                  key=lambda d: d.filename.casefold())
    groups, managing = dataset.default_acl_groups or [], dataset.managing_groups or []
    return _render(request, "dataset.html", dataset=dataset, documents=docs, version=version(dataset), my_documents=my_documents_routes.shown(),
                   kept=await _admin().kept_originals(docs),
                   tables=await service.tables_of(store, [d.doc_id for d in docs]),
                   group_options=await _group_options(store, groups, managing), chosen=without_open(groups), decided=bool(groups), managing=managing,
                   done=DONE.get(done, ""), **await _effect(store, dataset, groups, managing, dataset.active, False))


async def _effect(store, dataset, groups, managing, active, include_own) -> dict:
    """What the page says about saving these choices. ``groups`` has the one that everybody has if it will be open."""
    plan = await service.plan_dataset(store, dataset, groups, include_own)
    known = {g.name for g in await store.list_acl_groups()} | {OPEN}
    using = [w for w in await widgets.all_of(store) if w.who == "anyone" and dataset.id in w.datasets]
    return {"opened": OPEN in groups, "was_open": is_open(dataset), "files": plan.documents, "using": using, "effects": service.effects(plan), "own": plan.own, "things": service.things(plan.documents, plan.tables),
            "turning": None if active == dataset.active else ("on" if active else "off"),
            "nobody": not groups and bool(dataset.default_acl_groups), "undecided": not groups and not dataset.default_acl_groups,
            "unknown": [g for g in dict.fromkeys([*groups, *managing]) if g not in known],
            "readers": groups, "managers": [g for g in managing if g not in groups and OPEN not in groups], "both": [g for g in managing if g in groups or OPEN in groups],
            "saving_fixes": set(groups) == set(dataset.default_acl_groups or []) and not include_own}


@router.post("/api/datasets/create")
async def create_dataset(name: str = Form(""), description: str = Form("")):
    store, _, _ = _stores()
    dataset = await _run(service.create_dataset(store, name, description))
    return _go_to(dataset.id, "created")


@router.post("/api/datasets/{dataset_id}/preview", response_class=HTMLResponse)
async def preview_dataset(request: Request, dataset_id: int):
    store, _, _ = _stores()
    dataset = await _found(store.get_dataset(dataset_id), "Dataset")
    form = await request.form()
    groups, managing = reading_groups(dataset, _chosen(form, dataset.default_acl_groups), bool(form.get("open"))), _chosen(form, dataset.managing_groups, "managing")
    return _render(request, "dataset_effect.html", **await _effect(
        store, dataset, groups, managing, bool(form.get("active")), bool(form.get("include_own"))))


@router.post("/api/datasets/{dataset_id}")
async def save_dataset(request: Request, dataset_id: int):
    store, vectors, registry = _stores()
    dataset = await _found(store.get_dataset(dataset_id), "Dataset")
    form = await request.form()
    await _run(service.save_dataset(
        store, vectors, registry, dataset_id, name=form.get("name", ""), description=form.get("description", ""),
        groups=_chosen(form, dataset.default_acl_groups), managing=_chosen(form, dataset.managing_groups, "managing"),
        active=bool(form.get("active")), open_to_all=bool(form.get("open")),
        include_own=bool(form.get("include_own")), seen=form.get("seen")))
    if is_open(dataset) != bool(form.get("open")):
        name = (await store.get_dataset(dataset_id)).name
        await _admin()._record(request, f'Opened the dataset "{name}" to everyone' if form.get("open") else f'Closed the dataset "{name}" to people without its groups')
    return _go_to(dataset_id, "saved")


@router.get("/api/documents/{doc_id}/access", response_class=HTMLResponse)
async def access_form(request: Request, doc_id: str):
    store, _, _ = _stores()
    doc = await _found(store.get_document(doc_id), "Document")
    dataset = await store.get_dataset(doc.dataset_id) if doc.dataset_id else None
    theirs = (dataset.default_acl_groups or []) if dataset else []
    return _render(request, "document_access.html", doc=doc, dataset=dataset, theirs=theirs, version=version(doc),
                   group_options=await _group_options(store, theirs, doc.acl_groups or []))


@router.post("/api/documents/{doc_id}/access")
async def save_access(request: Request, doc_id: str):
    stores = _stores()
    doc = await _found(stores[0].get_document(doc_id), "Document")
    form = await request.form()
    groups = None
    if form.get("mode") != "dataset":
        groups = _chosen(form, doc.acl_groups or [])
        if not groups:
            raise HTTPException(422, "Choose at least one group.")
    await _run(service.set_document(*stores, doc_id, groups=groups, own=groups is not None, seen=form.get("seen")))
    return _go_to(doc.dataset_id, "access")


@router.get("/api/documents/{doc_id}/move", response_class=HTMLResponse)
async def move_form(request: Request, doc_id: str):
    store, _, _ = _stores()
    doc = await _found(store.get_document(doc_id), "Document")
    others = [d for d in await store.list_datasets(active_only=False) if d.id != doc.dataset_id]
    return _render(request, "document_move.html", doc=doc, datasets=others)


@router.post("/api/documents/{doc_id}/move/preview", response_class=HTMLResponse)
async def preview_move(request: Request, doc_id: str, dataset_id: int = Form(0), keep: str = Form("")):
    store, _, _ = _stores()
    plan, source, dataset = await _run(service.plan_move(store, doc_id, dataset_id, bool(keep)))
    return _render(request, "document_move_effect.html", effects=service.effects(plan), source=source, dataset=dataset,
                   groups=plan.targets[doc_id])


@router.post("/api/documents/{doc_id}/move")
async def move_document(doc_id: str, dataset_id: int = Form(0), keep: str = Form("")):
    stores = _stores()
    doc = await _found(stores[0].get_document(doc_id), "Document")
    await _run(service.move_document(*stores, doc_id, dataset_id, bool(keep)))
    return _go_to(doc.dataset_id or dataset_id, "moved")
