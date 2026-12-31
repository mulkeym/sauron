"""The page "My documents" and its data.

Whoever has a session may do here what ``src/datasets/access.py`` allows a manager. That is
checked at every request, with the dataset's lists as they are now. What a person may not
manage doesn't exist for them: the answer is 404, without a name.
"""
from __future__ import annotations

import asyncio
import html
import time
from pathlib import Path
from string import Template
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from src.api.routes_ingest import get_metadata_store, get_schema_registry, get_vector_store
from src.api.routes_sources import OriginalFileResponse
from src.auth.http import same_origin
from src.config import settings
from src.datasets import removal
from src.datasets.access import managed, manages, sees
from src.documents_page import links, pieces, view
from src.figures.service import image_bytes, reference
from src.ingestion.queue import Busy, ingest_queue
from src.ingestion.reading import TYPES as READABLE, explain
from src.ingestion.uploads import TooLarge, chunks_of, file_of_form, save_stream
from src.sources.service import presentation
from src.sources.storage import CHUNK_SIZE, OriginalStore

COOKIE = "sauron_my_documents"
STATIC = Path(__file__).parent / "static"
# The eye is the control panel's own file, so that both always show the same.
ICONS = {"eye.svg": "image/svg+xml", "eye.png": "image/png"}
FILES = {"page.css": "text/css", "page.js": "text/javascript", "theme.js": "text/javascript", **ICONS}
TYPES = (".pdf .docx .pptx .xlsx .xlsm .xls .csv .tsv .vsdx .emf .txt .md .conf .cfg .ini .yaml .yml .json .xml .log .sh .bat .ps1 "
         ".py .html .htm").split()
SHOTS = 4
NO_SESSION = "Your session here has ended, or hasn't begun. Write my documents to Sauron in Open WebUI to get a new link."
GONE = "This isn't here any more, or you no longer manage it."

# Names are compared and an upload is noted in one go, so that two of one name can't slip in together.
_naming = asyncio.Lock()


async def _guard(request: Request):
    """Off means: there is no such page. Changes only come from the page itself."""
    if not links.enabled():
        raise HTTPException(404)
    # The form that opens the page checks this too, but tells the person what is wrong.
    if request.method not in ("GET", "HEAD") and request.scope["endpoint"] is not open_page and not _own(request):
        raise HTTPException(403, "This request didn't come from the page itself.")


def _own(request: Request) -> bool:
    return same_origin(request.headers.get("origin", ""), links.address())


async def _person(request: Request) -> links.Person:
    person = await links.person(get_metadata_store(), request.cookies.get(COOKIE, ""))
    if person is None:
        raise HTTPException(401, NO_SESSION)
    return person


router = APIRouter(prefix=links.PATH, include_in_schema=False, dependencies=[Depends(_guard)])


# Opening the page

def _message(title: str, text: str, status: int = 200, button: str = "") -> HTMLResponse:
    page = Template((STATIC / "message.html").read_text())
    return HTMLResponse(page.substitute(base=urlsplit(links.address()).path, title=title, text=text, button=button), status)


def _used_link():
    return _message("This link has been used or is too old", "Each link works once, within 10 minutes. Write <b>my documents</b> "
                    "to Sauron in Open WebUI to get a new one.", 410)


def _wrong_address(origin: str):
    """Mostly a proxy that turns http into https, while Sauron's address still says http."""
    at = f"at <b>{html.escape(origin[:200])}</b>" if "://" in origin else "from somewhere else"
    return _message("Sauron's address isn't right", f"This page was opened {at}, but Sauron's address is set to "
                    f"<b>{html.escape(settings.figure_public_base_url)}</b>. An administrator can correct it in Sauron, under "
                    "<b>Settings → My documents</b>. Your link still works after that.", 403)


@router.get("/open/{token}")
async def look_at_link(token: str):
    if not await links.exists(get_metadata_store(), token):
        return _used_link()
    return _message("My documents", "Look after the files that Sauron answers from. This opens the page in this browser for one hour.",
                    button='<form method="post"><button class="btn main" autofocus>Continue</button></form>')


@router.post("/open/{token}")
async def open_page(token: str, request: Request):
    if not _own(request):
        return _wrong_address(request.headers.get("origin", ""))
    session = await links.redeem(get_metadata_store(), token)
    if session is None:
        return _used_link()
    site = urlsplit(links.address())
    response = RedirectResponse(links.address() + "/", 303)
    response.set_cookie(COOKIE, session, max_age=links.SESSION_SECONDS, path=site.path, secure=site.scheme == "https",
                        httponly=True, samesite="strict")
    return response


@router.get("")
async def without_slash():
    return RedirectResponse(links.address() + "/", 307)


@router.get("/")
async def page(request: Request):
    if await links.person(get_metadata_store(), request.cookies.get(COOKIE, "")) is None:
        return _message("Open this page from Open WebUI", "Write <b>my documents</b> to Sauron there. It answers with a link that "
                        "opens this page for an hour.", 401)
    return FileResponse(STATIC / "page.html", media_type="text/html")


def file_of(name: str) -> Path:
    return (Path(__file__).parents[1] / "admin/static" if name in ICONS else STATIC) / name


@router.get("/static/{name}")
async def static(name: str):
    if name not in FILES:
        raise HTTPException(404)
    return FileResponse(file_of(name), media_type=FILES[name])


# What a person may see

async def _dataset(dataset_id: int, person):
    dataset = await get_metadata_store().get_dataset(dataset_id)
    if dataset is None or not manages(dataset, person.groups):
        raise HTTPException(404, GONE)
    return dataset


async def _document(doc_id: str, person):
    doc = await get_metadata_store().get_document(doc_id)
    if doc is None or not doc.dataset_id or not sees(doc, person.groups):
        raise HTTPException(404, GONE)
    return doc, await _dataset(doc.dataset_id, person)


async def _rows(datasets, person) -> dict[int, list[dict]]:
    store = get_metadata_store()
    # Uploads first: a file that gets ready in between is then found twice, not missed.
    uploads, docs = await store.list_uploads(), await store.list_documents()
    jobs = {job.job_id: job for job in ingest_queue.list_jobs()}
    originals, numbers = OriginalStore(), {d.id for d in datasets}
    kept = await asyncio.to_thread(lambda: {
        d.doc_id for d in docs if d.dataset_id in numbers and originals.kept(d.doc_id, d.content_hash)})
    return {d.id: view.rows(d, docs, uploads, jobs, kept, person.groups) for d in datasets}


async def _row(row_id: str, dataset, person) -> dict:
    found = (await _rows([dataset], person))[dataset.id]
    row = next((r for r in found if r["id"] == row_id), None)
    if row is None:
        raise HTTPException(404, GONE)
    return row


@router.get("/api/me")
async def me(person=Depends(_person)):
    found = await managed(get_metadata_store(), person.groups)
    rows = await _rows(found.datasets, person)
    return {"name": person.username, "seconds": person.expires_at - int(time.time()), "reader_missing": found.reader_missing,
            "types": TYPES, "readable": READABLE, "max_mb": _limit_mb(),
            "datasets": [{"id": d.id, "name": d.name, "readers": list(d.default_acl_groups or []), "files": len(rows[d.id]),
                          "attention": sum(r["state"] in ("attention", "failed", "interrupted") for r in rows[d.id])}
                         for d in found.datasets]}


@router.get("/api/datasets/{dataset_id}/files")
async def files(dataset_id: int, person=Depends(_person)):
    dataset = await _dataset(dataset_id, person)
    return (await _rows([dataset], person))[dataset.id]


@router.get("/api/files/{doc_id}")
async def details(doc_id: str, person=Depends(_person)):
    doc, dataset = await _document(doc_id, person)
    store = get_metadata_store()
    changes = await store.list_activity(doc_id)
    history = [{"text": f"{c.action.capitalize()} by {view.who(c.who)}", "at": view.when(c.at)} for c in changes]
    if not any(c.action in ("added", "replaced") for c in changes):  # loaded before changes were recorded
        history.append({"text": f"Added by {view.who(doc.uploaded_by)}", "at": view.when(doc.created_at)})

    def pictures(figures):
        shots = []
        for figure in sorted(figures, key=lambda f: (f.get("page") or f.get("slide") or 0, f["figure_id"])):
            if len(shots) < SHOTS and (there := reference(doc, figure)):
                shots.append({"id": there["figure_id"], "caption": there["caption"], "place": there["page"] or there["slide"],
                              "width": there["width"], "height": there["height"]})
        return shots
    return {**await _row(doc_id, dataset, person), "summary": doc.summary or "", "history": history,
            "shots": await asyncio.to_thread(pictures, await store.list_figures([doc_id]))}


@router.get("/api/files/{doc_id}/pictures/{figure_id}")
async def picture(doc_id: str, figure_id: str, person=Depends(_person)):
    await _document(doc_id, person)
    try:
        raw, _ = await image_bytes(doc_id, figure_id, person.groups, get_metadata_store())
    except (OSError, ValueError):
        raise HTTPException(404, GONE) from None
    return Response(raw, media_type="image/png")


@router.get("/api/files/{doc_id}/original")
async def original(doc_id: str, person=Depends(_person)):
    doc, _ = await _document(doc_id, person)
    try:
        stream, size = await asyncio.to_thread(OriginalStore().open_verified, doc.doc_id, doc.content_hash)
    except (OSError, ValueError, TypeError):
        raise HTTPException(404, "Sauron doesn't have the original of this file.") from None
    _, mime, disposition = presentation(doc.filename, b"")  # without its first bytes, nothing opens in the browser

    async def chunks():
        while chunk := await asyncio.to_thread(stream.read, CHUNK_SIZE):
            yield chunk
    return OriginalFileResponse(chunks(), stream=stream, media_type=mime, headers={
        "Content-Disposition": disposition, "Content-Length": str(size)})


# Changes

def _limit_mb() -> int:
    return min(settings.documents_page_max_mb, settings.source_originals_max_mb)


def _refused(status: int, why: str, fix: str = "", **more) -> JSONResponse:
    return JSONResponse({"detail": why, "fix": fix, **more}, status)


def _file_name(header: str) -> str:
    """The last part of a path, without anything that isn't printed."""
    name = unquote(header).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable()).strip()
    stem, dot, ending = name.rpartition(".")
    return f"{stem[:240 - len(ending) - 1]}{dot}{ending}" if dot else name[:240]


def _another_name(name: str, taken: set[str]) -> str:
    stem, dot, ending = name.rpartition(".")
    number = 2
    while f"{stem} ({number}){dot}{ending}".lower() in taken:
        number += 1
    return f"{stem} ({number}){dot}{ending}"


def _too_large() -> JSONResponse:
    return _refused(413, f"This file is larger than {_limit_mb()} MB.", "Split it into smaller files, or ask an administrator to raise the limit.")


def _number(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and len(text) < 16 else -1


@router.post("/api/datasets/{dataset_id}/pieces/{key}")
async def piece(dataset_id: int, key: str, request: Request, person=Depends(_person)):
    """A piece of a large file, in a form. Says how much of the file is here."""
    await _dataset(dataset_id, person)
    at = _number(request.headers.get("x-at", ""))
    if not pieces.valid(key) or at < 0:
        return _refused(400, "This piece of a file has no place.", "Reload the page and upload the file again.")
    try:
        file = await file_of_form(request, pieces.MOST_MB * 1024**2)
        if file is None:
            return _refused(400, "This piece of a file is broken.", "Reload the page and upload the file again.")
        try:
            return {"have": await pieces.add(person.username, key, at, file.file, _limit_mb() * 1024**2)}
        finally:
            await file.close()
    except TooLarge:
        return _too_large()


@router.post("/api/datasets/{dataset_id}/files")
async def upload(dataset_id: int, request: Request, person=Depends(_person)):
    """One file, in a form or in the pieces sent before, with its name in a header. If that name is
    there, the person has to say what to do."""
    dataset = await _dataset(dataset_id, person)
    name = _file_name(request.headers.get("x-file-name", ""))
    ending = Path(name).suffix.lower()
    if not name or name.startswith("."):
        return _refused(400, "This file has no name.")
    if ending not in TYPES:
        told = explain("Only modern .vsdx" if ending in (".vsd", ".vdx", ".vsdm") else "appears to be a binary file", name)
        return _refused(415, told["why"], told["fix"])
    replaces = request.headers.get("x-replaces", "")
    old = None
    if replaces:
        old, its_dataset = await _document(replaces, person)
        if its_dataset.id != dataset.id:
            raise HTTPException(404, GONE)
    key, limit = request.headers.get("x-pieces", ""), _limit_mb() * 1024**2
    try:
        if key:
            size = _number(request.headers.get("x-size", ""))
            path = await pieces.take(person.username, key, size, ending)
            if path is None:
                return _refused(409, "This file didn't arrive completely.", "Try again.", again=True)
        else:
            file = await file_of_form(request, limit)
            if file is None:
                return _refused(400, "This page has changed since you opened it.", "Reload the page and upload the file again.")
            try:
                path, size = await save_stream(name, chunks_of(file), limit)
            finally:
                await file.close()
    except TooLarge:
        return _too_large()
    submitted = None
    try:
        if not size:
            return _refused(400, "This file is empty.")
        async with _naming:
            if old is None:
                there = {row["name"].lower(): row for row in (await _rows([dataset], person))[dataset.id]
                         if row["state"] not in ("failed", "interrupted")}
                if name.lower() in there:
                    if request.headers.get("x-if-exists") != "keep":
                        return _refused(409, f"{name} is already in this dataset.", same=there[name.lower()])
                    name = _another_name(name, set(there))
            submitted = await _submit(dataset, old, name, path, size, person)
    except Busy as busy:
        return _refused(409, str(busy))
    finally:
        if submitted is None and key:
            pieces.put_back(person.username, key, path)
        elif submitted is None:
            path.unlink(missing_ok=True)
    return JSONResponse(await _row(f"upload-{submitted}", dataset, person), 201)


async def _submit(dataset, old, name, path, size, person) -> str:
    store = get_metadata_store()
    await ingest_queue.start_worker(get_vector_store(), store)
    file = {"filename": name, "file_path": str(path), "size": size, "uploaded_by": person.username, "reader_groups": person.groups}
    if old is not None:
        return await ingest_queue.submit(store, action="replace", doc=old, **file)
    groups = list(dataset.default_acl_groups or [])
    return await ingest_queue.submit(store, dataset_id=dataset.id, acl_groups=groups, inherited_groups=groups, **file)


@router.post("/api/files/{doc_id}/read-again")
async def read_again(doc_id: str, person=Depends(_person)):
    doc, dataset = await _document(doc_id, person)
    store = get_metadata_store()
    if not await asyncio.to_thread(OriginalStore().kept, doc.doc_id, doc.content_hash):
        return _refused(409, f"Sauron doesn't have the original of {doc.filename}.", "Replace it with the file you have.")
    await ingest_queue.start_worker(get_vector_store(), store)
    try:
        await ingest_queue.submit(store, action="read again", doc=doc, uploaded_by=person.username)
    except Busy as busy:
        return _refused(409, str(busy))
    return await _row(doc_id, dataset, person)


@router.post("/api/files/{doc_id}/delete")
async def delete(doc_id: str, person=Depends(_person)):
    await _document(doc_id, person)
    store = get_metadata_store()
    if change := ingest_queue.changing(doc_id):
        await ingest_queue.cancel(store, change.job_id)  # if it still waits
    try:
        await removal.delete_document(store, get_vector_store(), get_schema_registry(), doc_id, person.username)
    except removal.GraphNotCleaned:
        return {"note": "Answers no longer use this file, but Sauron's knowledge graph still has some of it. Tell an administrator."}
    return {"note": ""}


@router.post("/api/uploads/{job_id}/remove")
async def take_back(job_id: str, person=Depends(_person)):
    """An upload that waits, or the note that one failed."""
    store = get_metadata_store()
    upload = await store.get_upload(job_id)
    dataset = await _dataset(upload.dataset_id, person) if upload else None
    if dataset is None or not view.visible_uploads(dataset, [upload], person.groups):
        raise HTTPException(404, GONE)
    if upload.state != "open":
        await store.close_upload(job_id)
    elif not await ingest_queue.cancel(store, job_id):
        return _refused(409, f"{upload.filename} is being read now.", "Delete it once it is ready.")
    return {"note": ""}
