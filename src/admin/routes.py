from src.branding import brand
from src.citations import page_label, render_citations
import asyncio
import hashlib
import json
import logging
import tempfile
import time
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path
from typing import List, Literal
from datetime import datetime, timezone

from fastapi import APIRouter, Request, Form, UploadFile, File, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from src.admin import sign_in_routes
from src.admin.assets import Branded, Marked
from src.api.routes_ingest import get_metadata_store, get_vector_store, get_schema_registry
from src.audit.statistics import KINDS, duration
from src.config import settings
from src.datasets.everyone import REFUSED, meant, named, without_open
from src.documents_page import links as documents_links
from src.ingestion.queue import ingest_queue
from src.ingestion.uploads import save_upload
from src.sso import store as sso
from src.sso.sessions import EMERGENCY

logger = logging.getLogger(__name__)


async def _require_admin_api(request: Request):
    if getattr(request.state, "person", None) is None:  # src/auth/http.py has looked already, if it stands in front
        request.state.person = await sign_in_routes.person_here(request)
    if request.url.path.startswith("/admin/api/"):
        if request.state.person is None:
            raise HTTPException(status_code=401, detail="Admin login required")
        from src.auth.http import from_here
        origin = request.headers.get("origin")
        if origin and not from_here(origin, request):
            raise HTTPException(status_code=403, detail="Admin requests must use the same origin")


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(_require_admin_api)])
TEMPLATE_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
templates.env.filters.update(named=named, typed=without_open)  # groups, as people read and as they type them
templates.env.add_extension(Marked)
templates.env.add_extension(Branded)
templates.env.globals["brand"] = brand
templates.env.globals["duration"] = duration
templates.env.globals["page_label"] = page_label
templates.env.globals["my_documents_front"] = documents_links.front


def _require_login(request: Request):
    """Check if request is authenticated, redirect to login if not."""
    if request.state.person is None:
        return RedirectResponse(url="/admin/login", status_code=302)
    return None


def _who(request: Request) -> str:
    """The name to put on record for a change. "admin" stands for the emergency account, whatever its name is."""
    person = request.state.person
    return "admin" if person.service_id == EMERGENCY else person.name


async def _record(request: Request, what: str) -> None:
    """Put a change of who may do what into the audit log."""
    await sso.record(get_metadata_store(), request.state.person.name, what, "change")


def _escape_html(s: str) -> str:
    import html as _html
    return _html.escape(str(s or ""), quote=True)


def _part(name: str, /, **context) -> str:
    """A template that is only a part of a page."""
    return templates.env.get_template(name).render(**context)


def _said(text: str, ok: bool = True) -> str:
    """What came of a click, shown beside the button."""
    return f'<span class="status-{"ok" if ok else "err"}">{_escape_html(text)}</span>'


def _is_on(value) -> bool:
    return str(value).strip().lower() in ("true", "1", "on", "yes")


def _names(text: str) -> list[str]:
    """What someone wrote with commas in between."""
    return [name.strip() for name in text.split(",") if name.strip()]


def _groups(names: list[str]) -> list[str]:
    """Names of groups that somebody typed or chose."""
    if meant(names):
        raise HTTPException(422, REFUSED)
    return names


def _count(number: int, one: str) -> str:
    return f"{number} {one}" if number == 1 else f"{number:,} {one}s"


def _citation_html(c, ordinal):
    from src.citations import citation_label, citation_url
    return _part("citation.html", ordinal=ordinal, name=citation_label(c), url=citation_url(c), snippet=c.get("snippet", ""))


NOT_FROM_A_FILE = {"map-reduce", "knowledge-graph", "metadata-context"}  # what stands in the place of a document


def _step_detail(step: str, output: dict) -> str:
    """What one step of answering a question found, for the Playground."""
    more = {}
    if step == "structured_lookup":
        more["sample"] = json.dumps((output.get("structured_trace") or {}).get("sample_rows", []), indent=2, default=str)
    if step in ("retrieve", "enrich"):
        files: dict[str, list] = {}
        chunks = output.get("retrieved_chunks") or []
        for chunk in sorted(chunks, key=lambda c: c.metadata.chunk_index):
            if chunk.metadata.doc_id not in NOT_FROM_A_FILE:
                files.setdefault(chunk.metadata.filename, []).append(chunk)
        more = {"files": sorted(files.items(), key=lambda file: -max(c.score for c in file[1])), "found": sum(map(len, files.values())),
                "notes": "\n\n".join(c.text for c in chunks if c.metadata.doc_id == "map-reduce"),
                "graph": "\n\n".join(c.text for c in chunks if c.metadata.filename == "knowledge_graph")}
    return _part("play_step.html", step=step, output=output, **more)


async def _play_result(store, question, answer, citations, user_groups, facts, *, warnings=(), steps=(), profile=None):
    """The answer as the Playground shows it, and the pictures in it. Without sources, ``citations`` is None."""
    from src.figures.presentation import inline_images
    from src.figures.service import answer_images, preview_html
    images = [] if citations is None else await answer_images(question, citations, user_groups, store, profile)
    cards = [(i, _citation_html(c if isinstance(c, dict) else c.model_dump(), i)) for i, c in enumerate(citations or [], 1)]
    text = render_citations(inline_images(answer, images, url_field="content_url"), citations or [], local_links=True)
    return _part("play_result.html", answer=text, figures=preview_html(images), citations=None if citations is None else cards, warnings=warnings,
                 groups=user_groups, facts=facts, steps=steps, names=STEPS_OF_ANSWERING), images


async def kept_originals(docs) -> set[str]:
    """The documents whose original file is still there, so that it can be read again."""
    from src.sources.storage import OriginalStore
    originals = OriginalStore()
    return await asyncio.to_thread(lambda: {d.doc_id for d in docs if originals.kept(d.doc_id, d.content_hash)})


@router.get("/documents", response_class=HTMLResponse)
async def documents_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    docs = await store.list_documents()
    datasets = await store.list_datasets(active_only=False)
    return templates.TemplateResponse(request, "documents.html", {
        "documents": docs, "kept": await kept_originals(docs), "datasets": [d for d in datasets if d.active], "dataset_of": {d.id: d for d in datasets}})

@router.get("/categories", response_class=HTMLResponse)
async def categories_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    categories = await store.list_categories()
    return templates.TemplateResponse(request, "categories.html", {"categories": categories, "active": "categories"})

@router.get("/proposals", response_class=HTMLResponse)
async def proposals_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    proposals = await store.list_proposals(status="pending")
    return templates.TemplateResponse(request, "proposals.html", {"proposals": proposals, "active": "proposals"})

@router.get("/connectors", response_class=HTMLResponse)
async def connectors_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    connectors = await store.list_web_connectors(active_only=False)
    apps = await store.list_datasets(active_only=False)
    return templates.TemplateResponse(request, "connectors.html", {"connectors": connectors, "datasets": apps, "active": "connectors"})


def _connector_form(
    name: str = Form(""), base_url: str = Form(""),
    dataset_id: int = Form(0), category: str = Form(""),
    acl_groups: str = Form(""), crawl_depth: int = Form(1),
    url_pattern: str = Form(""), max_pages: int = Form(100),
    additional_urls: str = Form(""), download_file_types: str = Form(""),
) -> dict:
    """The fields of a connector as they are stored, and what is wrong with them."""
    return {"name": name.strip(), "base_url": base_url.strip(), "dataset_id": dataset_id, "category": category.strip(),
            "acl_groups": _groups(_names(acl_groups)), "crawl_depth": crawl_depth, "url_pattern": url_pattern.strip(), "max_pages": max_pages,
            "additional_urls": [url.strip() for url in additional_urls.splitlines() if url.strip()],
            "download_file_types": [kind.lstrip(".") for kind in _names(download_file_types)],
            "problem": "" if name.strip() and base_url.strip() else "Enter a name and the first page."}


async def _connectors_again(done: str) -> HTMLResponse:
    """The whole list as it is now, whatever button was clicked."""
    store = get_metadata_store()
    return HTMLResponse(_part("connectors_list.html", connectors=await store.list_web_connectors(active_only=False),
                              datasets=await store.list_datasets(active_only=False), done=done),
                        headers={"HX-Retarget": "#connectors", "HX-Reswap": "outerHTML"})


@router.post("/api/connectors/create")
async def create_connector(connector: dict = Depends(_connector_form)):
    if problem := connector.pop("problem"):
        return HTMLResponse(_said(problem, False))
    await get_metadata_store().add_web_connector(**connector)
    return await _connectors_again(f"{connector['name']} was added. Click “Read now” to read it for the first time.")


@router.post("/api/connectors/{connector_id}/update")
async def update_connector(connector_id: int, connector: dict = Depends(_connector_form)):
    if problem := connector.pop("problem"):
        return HTMLResponse(_said(problem, False))
    await get_metadata_store().update_web_connector(connector_id, **connector)
    return await _connectors_again(f"{connector['name']} was changed. That counts from the next time it is read.")


_active_crawls: dict = {}  # connector_id -> {name, status, pages_found, pages_ingested, errors, started_at}


@router.post("/api/connectors/{connector_id}/crawl")
async def crawl_connector_now(connector_id: int):
    import asyncio, time
    store = get_metadata_store()
    conn = await store.get_web_connector(connector_id)
    if not conn:
        return HTMLResponse(_said("This connector is no longer there. Reload the page.", False))

    if connector_id in _active_crawls and _active_crawls[connector_id]["status"] == "crawling":
        return HTMLResponse(_part("crawl_started.html", already=True))

    _active_crawls[connector_id] = {
        "name": conn.name, "status": "crawling",
        "pages_found": 0, "pages_ingested": 0, "errors": [],
        "started_at": time.time(),
    }

    async def _run_crawl():
        from src.ingestion.web_crawler import crawl_connector
        await ingest_queue.start_worker(get_vector_store(), store)
        result = await crawl_connector(
            conn, store, ingest_queue, get_vector_store(),
            progress_callback=lambda stats: _active_crawls[connector_id].update(stats),
        )
        _active_crawls[connector_id]["status"] = "complete"
        _active_crawls[connector_id].update(result)
        logger.info(f"Crawl complete: {result}")

    asyncio.create_task(_run_crawl())
    return HTMLResponse(_part("crawl_started.html", already=False))


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    from src.config import settings
    entries = []
    log_path = Path(settings.audit_log_path)
    if log_path.exists():
        lines = log_path.read_text().strip().split("\n")
        for line in reversed(lines[-100:]):
            try:
                entry = json.loads(line)
                if isinstance(at := entry.get("timestamp"), (int, float)):
                    entry["timestamp"] = datetime.fromtimestamp(at, timezone.utc)
                entries.append(entry)
            except (ValueError, AttributeError, OverflowError, OSError):
                continue
    store = get_metadata_store()
    return templates.TemplateResponse(request, "audit.html", {
        "entries": entries, "active": "audit", "access": await sso.events(store), "kept": settings.access_log_days, "changes": await store.list_activity(),
        "dataset_names": {d.id: d.name for d in await store.list_datasets(active_only=False)}})

async def _recategorize_uncategorized(store):
    """Sweep uncategorized documents and try to assign them to existing categories."""
    import asyncio
    from src.knowledge.categorizer import categorize_document
    docs = await store.list_documents(None)
    uncategorized = [d for d in docs if d.category == "uncategorized"]
    recategorized = 0
    for doc in uncategorized:
        try:
            # Get text preview from first chunk
            from src.retrieval.vector_store import VectorStore
            from src.ingestion.embedder import embed_query
            vs = VectorStore()
            vector = embed_query(f"document {doc.doc_id}")
            chunks = vs.search(vector=vector, user_groups=["ALL"], top_k=1)
            preview = chunks[0].text[:500] if chunks else doc.filename

            cat_result = await asyncio.to_thread(
                categorize_document,
                filename=doc.filename, doc_type=doc.doc_type,
                text_preview=preview, metadata_store=store,
            )
            if not cat_result.is_new and cat_result.category != "uncategorized" and cat_result.confidence >= 0.5:
                await store.update_document_category(doc.doc_id, cat_result.category)
                recategorized += 1
                logger.info(f"Re-categorized '{doc.filename}' → '{cat_result.category}' (confidence: {cat_result.confidence})")
        except Exception as e:
            logger.error(f"Re-categorization failed for {doc.filename}: {e}")
    return recategorized


def _sorted_now(documents: int) -> str:
    """The end of a sentence about a new category."""
    return f" {_count(documents, 'document')} without a category now {'has' if documents == 1 else 'have'} one." if documents else ""


async def _category_row(name: str, editing: bool = False) -> HTMLResponse:
    category = await get_metadata_store().get_category(name)
    if category is None:
        raise HTTPException(status_code=404, detail="This category is no longer there")
    return HTMLResponse(_part("category.html", category=category, editing=editing))


@router.post("/api/proposals/{proposal_id}/approve")
async def approve_proposal(request: Request, proposal_id: int):
    store = get_metadata_store()
    await store.approve_proposal(proposal_id, approved_by=_who(request))
    return HTMLResponse(_part("decided.html", columns=7, text="Accepted." + _sorted_now(await _recategorize_uncategorized(store))))

@router.post("/api/proposals/{proposal_id}/reject")
async def reject_proposal(request: Request, proposal_id: int):
    store = get_metadata_store()
    await store.reject_proposal(proposal_id, rejected_by=_who(request))
    return HTMLResponse(_part("decided.html", columns=7, text="Rejected."))

@router.post("/api/categories/add")
async def add_category(
    name: str = Form(""),
    description: str = Form(""),
    acl_groups: str = Form(""),
    routing_keywords: str = Form(""),
    grs_number: str = Form(""),
):
    name = name.strip()
    if not name:
        return HTMLResponse(_said("Enter a name.", False))
    store = get_metadata_store()
    if await store.get_category(name):
        return HTMLResponse(_said(f"There is already a category called {name}.", False))
    await store.add_category(name=name, description=description.strip(), acl_groups=_groups(_names(acl_groups)), routing_keywords=_names(routing_keywords), grs_number=grs_number.strip())
    said = f"{name} was added." + _sorted_now(await _recategorize_uncategorized(store))
    return HTMLResponse(_said(said) + _part("categories_list.html", categories=await store.list_categories(), swapped=True))


@router.get("/api/categories/{name}/row")
async def category_row(name: str):
    return await _category_row(name)


@router.get("/api/categories/{name}/edit")
async def edit_category_form(name: str):
    return await _category_row(name, editing=True)


@router.post("/api/categories/{name}/update")
async def update_category(
    name: str,
    description: str = Form(""),
    grs_number: str = Form(""),
    acl_groups: str = Form(""),
    routing_keywords: str = Form(""),
):
    from sqlalchemy import update
    from src.db.models import Category
    async with get_metadata_store().session_factory() as session:
        await session.execute(update(Category).where(Category.name == name).values(
            description=description.strip(), grs_number=grs_number.strip(), acl_groups=_groups(_names(acl_groups)), routing_keywords=_names(routing_keywords)))
        await session.commit()
    return await _category_row(name)


@router.delete("/api/categories/{name}")
async def delete_category(name: str):
    store = get_metadata_store()
    from sqlalchemy import delete as sql_delete
    from src.db.models import Category
    async with store.session_factory() as session:
        await session.execute(sql_delete(Category).where(Category.name == name))
        await session.commit()
    return HTMLResponse("")


# ---- Table hints (extensible text-to-SQL domain knowledge) ----
# Impl functions are the testable core; routes are thin wrappers. Like the other
# admin /api routes, these rely on the /admin-prefix protection (no per-route auth).

async def create_hint_impl(scope_type, scope_value, hint_type, target_column,
                           payload, provenance="curated", confidence=1.0, created_by=""):
    """Persist one SchemaHint and register it live. Returns its id."""
    from src.api.routes_ingest import get_metadata_store, get_hint_store
    from src.db.hint_store import SchemaHint
    ms = get_metadata_store()
    hint = SchemaHint(scope_type=scope_type, scope_value=scope_value, hint_type=hint_type,
                      target_column=target_column, payload=payload or {},
                      provenance=provenance, confidence=confidence, created_by=created_by)
    hint.id = await ms.save_hint(hint)
    get_hint_store().register(hint)
    return hint.id


async def bulk_import_hints_impl(items, created_by=""):
    """Persist + register a list of hint dicts (see create_hint_impl args).
    Returns the count imported. Skips malformed entries."""
    n = 0
    for it in items:
        try:
            await create_hint_impl(
                scope_type=it["scope_type"], scope_value=it["scope_value"],
                hint_type=it["hint_type"], target_column=it.get("target_column"),
                payload=it.get("payload") or {}, provenance=it.get("provenance", "curated"),
                confidence=it.get("confidence", 1.0), created_by=created_by)
            n += 1
        except Exception:
            continue
    return n


async def delete_hint_impl(hint_id):
    """Delete a hint by id and rebuild the live HintStore from persistence."""
    from src.api.routes_ingest import get_metadata_store, get_hint_store
    from src.ingestion.tabular_ingest import populate_hint_store
    await get_metadata_store().delete_hint(int(hint_id))
    store = get_hint_store()
    store.clear()
    await populate_hint_store(get_metadata_store(), store)


@router.post("/api/hints")
async def create_hint_route(request: Request, body: dict):
    hid = await create_hint_impl(
        scope_type=body["scope_type"], scope_value=body["scope_value"],
        hint_type=body["hint_type"], target_column=body.get("target_column"),
        payload=body.get("payload") or {}, provenance=body.get("provenance", "curated"),
        confidence=body.get("confidence", 1.0), created_by=body.get("created_by") or _who(request))
    return {"id": hid}


@router.post("/api/hints/bulk")
async def bulk_import_hints_route(request: Request, body: dict):
    return {"imported": await bulk_import_hints_impl(body.get("hints", []),
                                                     created_by=body.get("created_by") or _who(request))}


@router.get("/api/hints")
async def list_hints_route():
    from src.api.routes_ingest import get_metadata_store
    hints = await get_metadata_store().load_all_hints()
    return {"hints": [vars(h) | {"created_at": str(h.created_at)} for h in hints]}


def _build_hints_view(hints, datasets):
    """Group SchemaHints by scope into a template-ready view-model. Pure/sync.
    Returns [{"scope_label": str, "hints": [hint-dict, ...]}, ...] with category
    scopes before dataset scopes. hint-dict carries hint_type/target_column/
    provenance/confidence, plus either entries+count (value_glossary) or text (notes)."""
    ds_name = {str(d.id): d.name for d in datasets}

    def scope_label(h):
        if h.scope_type == "dataset":
            name = ds_name.get(str(h.scope_value))
            return f"dataset = {name} (id {h.scope_value})" if name else f"dataset = {h.scope_value}"
        return f"category = {h.scope_value}"

    type_order = {"table_note": 0, "column_note": 1, "value_glossary": 2}
    groups: dict[str, list] = {}
    for h in hints:
        groups.setdefault(scope_label(h), []).append(h)

    out = []
    for label in sorted(groups, key=lambda l: (0 if l.startswith("category") else 1, l.lower())):
        hint_dicts = []
        for h in sorted(groups[label], key=lambda h: (type_order.get(h.hint_type, 9), h.target_column or "")):
            d = {"hint_type": h.hint_type, "target_column": h.target_column,
                 "provenance": h.provenance, "confidence": h.confidence}
            if h.hint_type == "value_glossary":
                payload = h.payload if isinstance(h.payload, dict) else {}
                d["entries"] = [{"code": k, "meaning": payload[k]} for k in sorted(payload)]
                d["count"] = len(d["entries"])
            else:
                d["text"] = h.payload.get("text", "") if isinstance(h.payload, dict) else ""
            hint_dicts.append(d)
        out.append({"scope_label": label, "hints": hint_dicts})
    return out


@router.get("/hints", response_class=HTMLResponse)
async def hints_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    hints = await store.load_all_hints()
    datasets = await store.list_datasets(active_only=False)
    return templates.TemplateResponse(request, "hints.html",
                                      {"groups": _build_hints_view(hints, datasets), "active": "hints"})


@router.delete("/api/hints/{hint_id}")
async def delete_hint_route(hint_id: int):
    await delete_hint_impl(hint_id)
    return {"ok": True}


@router.post("/api/documents/read-again")
async def read_documents_again(request: Request, doc_ids: list[str] = Form([])):
    """Queue documents to be read from their kept originals. They stay the same documents."""
    chosen = set(doc_ids)
    docs = [d for d in await get_metadata_store().list_documents() if d.doc_id in chosen]
    kept = await kept_originals(docs)
    ready = [d for d in docs if d.doc_id in kept]
    if ready:
        await ingest_queue.start_worker(get_vector_store(), get_metadata_store())
    for doc in ready:
        if not ingest_queue.changing(doc.doc_id):
            await ingest_queue.submit(get_metadata_store(), action="read again", doc=doc, uploaded_by=_who(request))
    return HTMLResponse(_part("read_again.html", ready=ready, missing=[d.filename for d in docs if d.doc_id not in kept]))


async def _document_row(request: Request, doc_id: str, editing: bool = False, saved: bool = False):
    from src.datasets.service import version
    store = get_metadata_store()
    doc = await store.get_document(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    dataset = await store.get_dataset(doc.dataset_id) if doc.dataset_id else None
    return templates.TemplateResponse(request, "document_row.html", {
        "doc": doc, "kept": await kept_originals([doc]), "dataset_of": {dataset.id: dataset} if dataset else {}, "editing": editing, "saved": saved,
        "version": version(doc), "categories": [c.name for c in await store.list_categories()] if editing else []})


@router.get("/api/documents/{doc_id}/edit")
async def edit_document_form(request: Request, doc_id: str):
    return await _document_row(request, doc_id, editing=True)


@router.get("/api/documents/{doc_id}/row")
async def document_row(request: Request, doc_id: str):
    return await _document_row(request, doc_id)


@router.put("/api/documents/{doc_id}")
async def update_document(request: Request, doc_id: str, category: str = Form(""), acl_groups: str = Form(""),
                          seen: str | None = Form(None)):
    from src.datasets.service import Outdated, set_document
    groups = _groups(_names(acl_groups))
    try:
        await set_document(get_metadata_store(), get_vector_store(), get_schema_registry(), doc_id,
                           groups=groups, category=category or "uncategorized", seen=seen)
    except Outdated as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except LookupError:
        raise HTTPException(status_code=404, detail="Document not found") from None
    except Exception:
        logging.getLogger(__name__).exception("Document permission synchronization failed for %s", doc_id)
        raise HTTPException(status_code=503, detail="Document permission update did not finish. Retry saving the document.")
    return await _document_row(request, doc_id, saved=True)


@router.delete("/api/documents/{doc_id}")
async def delete_document(request: Request, doc_id: str):
    from src.datasets import removal
    # Do not return success while a background cleanup may still fail silently.
    # The next insertion also reconciles stale IDs if this request is interrupted.
    try:
        await removal.delete_document(get_metadata_store(), get_vector_store(), get_schema_registry(), doc_id, _who(request))
    except removal.GraphNotCleaned as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return HTMLResponse("")


@router.get("/playground", response_class=HTMLResponse)
async def playground_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    apps = await store.list_datasets()
    personas = await store.list_personas(active_only=True)
    uncovered = await store.uncovered_document_groups()
    return templates.TemplateResponse(request, "playground.html", {
        "datasets": apps,
        "personas": personas,
        "uncovered_groups": uncovered,
    })


_playground_jobs: dict = {}

from src.api.query_jobs import STEP_LABELS as _STEP_LABELS


def _classify_substep_label(name: str) -> str:
    """Friendly label for a live classify sub-step; '' for anything else
    (including classify.done, which clears the active sub-step)."""
    if name in ("classify.hints", "classify.llm", "classify.strategy"):
        return _STEP_LABELS.get(name, "")
    return ""


def _record_substep(query_id: str, name: str) -> None:
    """Live progress-reporter target for the playground: record the current
    classify sub-step on the job dict so the status poll can show it. Unknown
    query ids are ignored (job may have been evicted)."""
    job = _playground_jobs.get(query_id)
    if job is None:
        return
    if name == "classify.done":
        job["active_substep"] = ""
    else:
        label = _classify_substep_label(name)
        if label:
            job["active_substep"] = label


STEPS_OF_ANSWERING = {
    "cache_check": "Look for an earlier answer", "scope": "Check which documents count", "classify": "Choose how to search", "structured_lookup": "Look in tables",
    "retrieve": "Find passages", "enrich": "Look in the knowledge graph", "synthesize": "Write and check the answer"}


async def _run_playground_with_deadline(query_id, coroutine, timeout):
    """Give Playground the same overall ceiling as asynchronous API jobs."""
    try:
        await asyncio.wait_for(coroutine, timeout=timeout)
    except asyncio.TimeoutError:
        job = _playground_jobs.get(query_id)
        if job is not None and job.get("step") != "complete":  # What follows an answer can't take it back.
            job.update(step="error", result_html="", active_substep="",
                       error=f"The time limit of {timeout} seconds was reached at the step “{STEPS_OF_ANSWERING.get(job.get('step'), 'Start')}”. Try again, or raise the limit under Settings, Models.")


@router.post("/api/playground/start")
async def playground_start(request: Request, question: str = Form(""), play_user: str = Form("mike"), mode: str = Form("full"), app_id: int = Form(0), skip_cache: str = Form("false")):
    import uuid, asyncio
    from fastapi.responses import JSONResponse

    if not question.strip():
        return JSONResponse({"error": "No question"})

    query_id = str(uuid.uuid4())[:8]
    store = get_metadata_store()
    user_groups = await store.resolve_play_user_groups(play_user)

    # Look up doc_ids for the selected dataset, filtered by user's ACL groups
    allowed_doc_ids, dataset_ids = None, [app_id] if app_id else None
    if app_id:
        docs = await store.list_documents(user_groups)
        allowed_doc_ids = [d.doc_id for d in docs if d.dataset_id == app_id]

    _playground_jobs[query_id] = {"step": "classify", "result_html": "", "error": "", "step_detail": "", "completed_steps": [], "active_substep": ""}

    inbound_headers = request.headers
    from src.generation.llm_client import resolve_llm_identity
    _llm_sid, _llm_aid = resolve_llm_identity(headers=inbound_headers, agent_id=play_user)
    _playground_jobs[query_id]["llm_session_id"] = _llm_sid
    _playground_jobs[query_id]["llm_agent_id"] = _llm_aid

    async def run_query():
        from src.generation.llm_client import llm_session
        from src.retrieval import index_model
        from src.retrieval.services import NotAvailable
        from src.audit import answers
        from src.audit.activity import query_activity_span
        recording = AsyncExitStack()
        span = await recording.enter_async_context(query_activity_span(
            source="playground", tool="playground",
            username=play_user, user_groups=user_groups,
            query_text=question,
        ))
        _session_cm = ExitStack()
        _session_cm.enter_context(llm_session(session_id=_llm_sid, agent_id=_llm_aid))
        try:
            _session_cm.enter_context(index_model.question())
            asked = time.time()

            # Check query cache first (unless skip_cache is set) — shared decision
            # (same embed -> lookup -> judge path the public query API uses).
            from src.agent.profiles import active_snapshot
            answer_profile = active_snapshot()
            _skip_cache = skip_cache == "true"
            _playground_jobs[query_id]["step"] = "cache_check"
            from src.retrieval.query_cache import judged_cache_lookup, cache_store
            _decision = await judged_cache_lookup(question, user_groups, skip_cache=_skip_cache, metadata_store=store, dataset_ids=dataset_ids, allowed_doc_ids=allowed_doc_ids, mode=mode, answer_profile=answer_profile)
            query_vector = _decision.query_vector
            cached = _decision.cached
            cache_time = _decision.cache_time
            judge_time = _decision.judge_time
            judgment = _decision.judgment or {}
            cache_accepted = _decision.accepted

            if cached and not cache_accepted:
                # Judge rejected — clear cached so we fall through to full pipeline
                cached = None
                _playground_jobs[query_id]["step"] = "classify"

            if cache_accepted:
                from src.retrieval.models import Citation
                cached_age = time.time() - cached.get("cached_at", 0)
                if cached_age < 3600:
                    age_str = f"{int(cached_age)} seconds ago"
                elif cached_age < 86400:
                    age_str = f"{_count(int(cached_age / 3600), 'hour')} ago"
                else:
                    age_str = f"{_count(int(cached_age / 86400), 'day')} ago"

                citations = cached.get("citations", [])
                result_html, images = await _play_result(store, question, cached["answer"], citations, user_groups, [
                    ("Taken from", f"an earlier answer, {age_str}"), ("That question was", cached.get("cached_query", "")),
                    ("Why it fits", f"{judgment.get('reason') or 'It asks for the same'} ({int(judgment.get('confidence', 0) * 100)}% sure)"),
                    ("Time", duration(cache_time + judge_time))], profile=answer_profile)

                _playground_jobs[query_id] = {"step": "complete", "result_html": result_html, "error": ""}
                span.cache_hit = True
                span.strategy = "cache"
                answers.made({"response_kind": "answer"})
                answers.sent([Citation(**c) for c in citations], [], images)
                # Log cache hit metric
                try:
                    from src.retrieval.metrics import QueryMetricsCollector
                    m = QueryMetricsCollector(query_text=question, user_groups=user_groups, cache_hit=True,
                        total_time_seconds=round(cache_time + judge_time, 2), docs_cited=len(citations))
                    m.log_summary()
                    await m.save()
                except Exception:
                    pass
                return

            # No cache hit — proceed with full pipeline
            _playground_jobs[query_id]["step"] = "classify"

            # Graph-only mode: bypass the full pipeline, use LightRAG directly
            if mode == "graph_only":
                _playground_jobs[query_id]["step"] = "enrich"
                from src.knowledge.graph_rag import query_graph
                start_time = time.time()
                from src.retrieval.query_scope import resolve_query_scope
                from src.agent.synthesizer import edition_clarification
                scope = await resolve_query_scope(user_groups, store, dataset_ids=dataset_ids,
                    allowed_doc_ids=allowed_doc_ids, mode=mode, answer_profile=answer_profile, question=question)
                clarification = edition_clarification({'answer_profile':answer_profile,
                    'revision_missing_details':scope.missing_details, 'warnings':scope.warnings})
                if clarification:
                    result = {'context':clarification['answer']}
                else:
                    result = await query_graph(question, mode="hybrid", user_groups=user_groups,
                        dataset_ids=dataset_ids, allowed_doc_ids=list(scope.doc_ids))
                    if scope.warnings:
                        result['context'] = result.get('context','') + '\n\n' + '\n'.join(scope.warnings)
                elapsed = round(time.time() - start_time, 1)
                answer = result.get("context") or "The knowledge graph has nothing about this."
                answers.made({"response_kind": "clarification" if clarification else "answer" if result.get("context")
                              else "insufficient_evidence"})

                result_html, _ = await _play_result(store, question, answer, None, user_groups,
                                                    [("Taken from", "the knowledge graph"), ("Time", duration(elapsed))])
                _playground_jobs[query_id] = {"step": "complete", "result_html": result_html, "error": ""}
                return

            from src.agent.graph import create_agent_graph
            from src.agent.state import AgentState
            from langgraph.graph import END

            # Build graph WITHOUT synthesize — we'll stream that separately
            from src.agent.classifier import classify_query
            from src.agent.strategies.analytical import retrieve_analytical
            from src.agent.strategies.cross_reference import retrieve_cross_reference
            from src.agent.state import QueryType
            from langgraph.graph import StateGraph

            vs = get_vector_store()
            sr = get_schema_registry()
            ms = get_metadata_store()

            graph = create_agent_graph(vector_store=vs, schema_registry=sr, metadata_store=ms, include_synthesize=False)

            initial_state = AgentState(
                question=question, user_groups=user_groups, query_type=None, sub_tasks=[],
                retrieved_chunks=[], sql_results=[], retrieval_attempts=0,
                needs_reretrieval=False, answer="", citations=[], warnings=[],
                skip_graph=(mode == "vector_only"),
                answer_profile=answer_profile,
                dataset_ids=dataset_ids,
                **({"allowed_doc_ids": allowed_doc_ids} if allowed_doc_ids is not None else {}),
            )
            # Live classify sub-step reporter -> records onto the job dict, which
            # the status poll returns whole, so the UI can show what classify is doing.
            initial_state["progress"] = lambda name, detail=None: _record_substep(query_id, name)

            # Node execution order — retrieve and enrich run in parallel after classify.
            # merge is a no-op (instant), so we skip it in the UI and jump to synthesize.
            _STEP_ORDER = ["classify", "retrieve", "enrich", "merge", "synthesize"]

            steps_data = [{"step": "cache_check", "time": cache_time, "output": {"result": "miss"}}]
            _playground_jobs[query_id]["completed_steps"].append({"step": "cache_check", "time": cache_time, "detail": _step_detail("cache_check", {})})
            step_start = time.time()
            # Seed from initial_state so base keys (question, user_groups, ...) are
            # present: astream(stream_mode="updates") only emits per-node output
            # deltas, so node updates alone never carry the original question.
            final_state = dict(initial_state)
            # Show classify as the first active step
            _playground_jobs[query_id]["step"] = "classify"

            # Track per-node start times for parallel branches
            _node_starts = {}
            _completed_nodes = set()

            async for event in graph.astream(initial_state, stream_mode="updates"):
                now = time.time()
                for node_name, node_output in event.items():
                    # Use per-node start time if available, else fall back to step_start
                    node_elapsed = round(now - _node_starts.pop(node_name, step_start), 2)
                    output = dict(node_output) if isinstance(node_output, dict) else {}
                    _completed_nodes.add(node_name)

                    # What was found is only put together here, which has no step of its own.
                    if node_name != "merge":
                        # Structured lookup is computed inside the retrieve node; emit it as
                        # its own step (displayed before Retrieve) when a trace is present.
                        if node_name == "retrieve" and output.get("structured_trace"):
                            st = output["structured_trace"]
                            steps_data.append({"step": "structured_lookup", "time": 0.0, "output": {"structured_trace": st}})
                            _playground_jobs[query_id]["completed_steps"].append(
                                {"step": "structured_lookup", "time": 0.0, "detail": _step_detail("structured_lookup", output)})
                        step_entry = {"step": node_name, "time": node_elapsed, "detail": _step_detail(node_name, output)}
                        steps_data.append({"step": node_name, "time": node_elapsed, "output": output})
                        _playground_jobs[query_id]["completed_steps"].append(step_entry)

                    # Determine what's running next
                    if node_name == "classify":
                        # After classify, retrieve + enrich start in parallel
                        _node_starts["retrieve"] = now
                        _node_starts["enrich"] = now
                        _playground_jobs[query_id]["step"] = "retrieve"
                        _playground_jobs[query_id]["step_detail"] = ""
                        _playground_jobs[query_id]["active_substep"] = ""  # classify done
                    elif node_name in ("retrieve", "enrich"):
                        # If both parallel branches done, next is synthesize
                        if "retrieve" in _completed_nodes and "enrich" in _completed_nodes:
                            _playground_jobs[query_id]["step"] = "synthesize"
                            _playground_jobs[query_id]["step_detail"] = ""
                        else:
                            # Show whichever parallel branch is still running
                            still_running = "enrich" if node_name == "retrieve" else "retrieve"
                            _playground_jobs[query_id]["step"] = still_running
                            _playground_jobs[query_id]["step_detail"] = ""
                    elif node_name == "merge":
                        _playground_jobs[query_id]["step"] = "synthesize"
                        _playground_jobs[query_id]["step_detail"] = ""
                    else:
                        _playground_jobs[query_id]["step_detail"] = _step_detail(node_name, output)

                    step_start = now
                    if isinstance(node_output, dict):
                        from src.agent.state import accumulate
                        accumulate(final_state, node_output)

            # Use the same synthesis and structured clarification contract as the
            # API and profile preview. Do not stream the model's JSON envelope.
            from src.agent.synthesizer import synthesize_answer
            _playground_jobs[query_id]["step"] = "synthesize"
            synth_start = time.time()
            _playground_jobs[query_id]["active_substep"] = f"waiting for the model, at most {duration(settings.vllm_request_timeout)} for each call"
            checked = await asyncio.to_thread(synthesize_answer, final_state)
            _playground_jobs[query_id]["active_substep"] = ""
            final_state.update(checked)
            answer = checked["answer"]
            synth_elapsed = round(time.time() - synth_start, 2)
            steps_data.append({"step": "synthesize", "time": synth_elapsed,
                               "output": {"answer": answer, "citations": final_state["citations"]}})
            _playground_jobs[query_id]["completed_steps"].append(
                {"step": "synthesize", "time": synth_elapsed,
                 "detail": _step_detail("synthesize", {"answer": answer, "citations": final_state["citations"]})})

            total_time = time.time() - asked  # Some steps run side by side, so their sum is more.
            chunks = final_state.get("retrieved_chunks", [])
            query_type = str(final_state.get("query_type", "lookup"))

            # Citations: use the synthesizer's list (final_state["citations"]) as the
            # single source of truth — it already dedupes by doc, looks up source_url,
            # excludes synthetic chunks, AND adds structured/SQL source-document
            # citations. ANALYTICAL answers carry no chunks, so rebuilding from
            # `chunks` here (as this handler used to) dropped those SQL citations.
            citations = final_state.get("citations", [])

            result_html, images = await _play_result(store, question, answer, citations, user_groups, [
                ("Kind of question", KINDS.get(query_type, query_type)), ("Passages used", len(chunks)), ("Time", duration(total_time))],
                warnings=final_state.get("warnings", []), steps=_playground_jobs[query_id]["completed_steps"], profile=answer_profile)
            answers.sent(citations, final_state.get("warnings", []), images)

            _playground_jobs[query_id] = {"step": "complete", "result_html": result_html, "error": ""}
            span.strategy = query_type or ""
            await recording.aclose()  # The person has the answer. What follows only helps later ones.

            # Cache the result for future queries
            try:
                citation_dicts = [c.model_dump() for c in citations]
                source_ids = list({c.doc_id for c in citations})
                if query_vector is not None and not final_state.get("warnings"):
                    cache_store(
                        query_text=question, query_vector=query_vector,
                        answer=answer, citations=citation_dicts,
                        user_groups=user_groups, source_doc_ids=source_ids, scope_revision=_decision.scope_revision,
                    )
            except Exception:
                pass

            # Log query metrics
            try:
                from src.retrieval.metrics import QueryMetricsCollector
                SYNTHETIC_IDS = {"map-reduce", "knowledge-graph", "metadata-context"}
                metrics = QueryMetricsCollector(
                    query_text=question,
                    query_type=query_type,
                    strategy_used=query_type,  # sweep, lookup, etc.
                    user_groups=user_groups,
                    docs_cited=len(citations),
                    answer_length=len(answer),
                    context_chars=len(context) if 'context' in dir() else 0,
                    cache_hit=False,
                    total_time_seconds=round(total_time, 2),
                )
                # Count docs from chunks
                all_doc_ids = {c.metadata.doc_id for c in chunks if c.metadata.doc_id not in SYNTHETIC_IDS}
                metrics.docs_discovered = len(all_doc_ids)

                metrics.docs_relevant = len(final_state.get("relevant_doc_ids") or [])

                # Extract step timings
                for s in steps_data:
                    if s["step"] == "retrieve":
                        metrics.retrieval_time = s["time"]
                    elif s["step"] == "synthesize":
                        metrics.synthesis_time = s["time"]

                metrics.log_summary()
                await metrics.save()
            except Exception:
                pass

            # Log relevance feedback for adaptive retrieval
            try:
                from src.retrieval.feedback import log_feedback
                SYNTHETIC_IDS = {"map-reduce", "knowledge-graph", "metadata-context"}

                cited_ids = [c.doc_id for c in citations]

                doc_fn_map = {c.metadata.doc_id: c.metadata.filename for c in chunks
                              if c.metadata.doc_id not in SYNTHETIC_IDS}
                await log_feedback(
                    query_text=question,
                    query_vector=query_vector,
                    query_type=query_type,
                    user_groups=user_groups,
                    cited_doc_ids=cited_ids,
                    relevant_doc_ids=list(final_state.get("relevant_doc_ids") or []),
                    irrelevant_doc_ids=[],  # a passage that doesn't fit says nothing about the rest of its document
                    doc_filenames=doc_fn_map,
                )
            except Exception:
                pass

            # Log strategy memory
            try:
                from src.retrieval.strategy_memory import log_strategy_result
                await log_strategy_result(
                    query_text=question,
                    query_type=query_type,
                    strategy_used=query_type,
                    docs_discovered=len({c.metadata.doc_id for c in chunks if c.metadata.doc_id not in {"map-reduce", "knowledge-graph", "metadata-context"}}),
                    docs_relevant=len(final_state.get("relevant_doc_ids") or []),
                    docs_cited=len(citations),
                    answer_length=len(answer),
                    total_time_seconds=round(total_time, 2),
                )
            except Exception:
                pass

        except Exception as e:
            import traceback
            _playground_jobs[query_id] = {"step": "error", "result_html": "", "error": str(e) if isinstance(e, NotAvailable) else f"{e}\n{traceback.format_exc()}"}
            span.failed(e)
        except asyncio.CancelledError:  # Only the overall deadline ends it early.
            span.failed(TimeoutError(f"Stopped after {settings.answer_time_limit} seconds"))
            raise
        finally:
            _session_cm.close()
            await recording.aclose()

    asyncio.create_task(_run_playground_with_deadline(query_id, run_query(), settings.answer_time_limit))
    return JSONResponse({"query_id": query_id})


@router.get("/api/playground/status/{query_id}")
async def playground_status(query_id: str):
    from fastapi.responses import JSONResponse
    job = _playground_jobs.get(query_id, {"step": "error", "error": "Not found"})
    return JSONResponse(job)


@router.get("/api/playground/stream/{query_id}")
async def playground_stream(query_id: str):
    """SSE endpoint that streams the synthesized answer token by token."""
    from fastapi.responses import StreamingResponse

    # Sync generator: Starlette runs it in a threadpool, so the blocking
    # generate_stream() (synchronous `requests` to the LLM) does NOT block the
    # asyncio event loop. Running it as an `async def` starved the loop and made
    # concurrent /status polls fail ("Failed to fetch") during long generations.
    def event_stream():
        import time

        # Wait for the job to reach synthesize step with context ready
        for _ in range(1500):  # ~5 min at 0.2s
            job = _playground_jobs.get(query_id, {})
            if job.get("stream_ready"):
                break
            if job.get("step") in ("complete", "error"):
                return
            time.sleep(0.2)

        context_data = job.get("stream_context")
        if not context_data:
            return

        from src.generation.llm_client import generate_stream
        from src.generation.reasoning import answer_generation_kwargs
        from src.agent.synthesizer import get_system_prompt, USER_PROMPT_TEMPLATE, _strip_reasoning_artifacts
        from src.config import settings as _cfg

        try:
            from src.citations import CitationStream
            pack = context_data["evidence_pack"]
            display_stream = CitationStream(pack.citations, aliases=pack.aliases)
            full_text = ""
            for token in generate_stream(
                system_prompt=get_system_prompt(),
                user_prompt=USER_PROMPT_TEMPLATE.format(
                    context=context_data["context"],
                    question=context_data["question"],
                ),
                max_tokens=_cfg.llm_max_output_tokens,
                session_id=job.get("llm_session_id"),
                agent_id=job.get("llm_agent_id"),
                **answer_generation_kwargs(),
            ):
                full_text += token
                visible = display_stream.feed(token)
                if visible:
                    yield f"data: {json.dumps({'token': visible})}\n\n"

            trailing = display_stream.feed('', final=True)
            if trailing:
                yield f"data: {json.dumps({'token': trailing})}\n\n"

            # Send cleaned final answer
            from src.agent.synthesizer import finalize_answer
            finalized = finalize_answer({}, full_text, pack)
            cleaned = render_citations(finalized["answer"], finalized["citations"])
            yield f"data: {json.dumps({'done': True, 'answer': cleaned})}\n\n"

            # Store the final answer back in the job for citations
            _playground_jobs[query_id]["streamed_answer"] = cleaned
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/api/playground/query")
async def playground_query(question: str = Form(""), play_user: str = Form("mike")):
    if not question.strip():
        return HTMLResponse('<div class="status-err">Please enter a question.</div>')

    store = get_metadata_store()
    user_groups = await store.resolve_play_user_groups(play_user)

    from src.audit.activity import query_activity_span

    async with query_activity_span(
        source="playground", tool="playground",
        username=play_user, user_groups=user_groups,
        query_text=question,
    ) as span:
        try:
            from src.agent.graph import run_agent_with_trace
            from src.retrieval import index_model
            with index_model.question():
                result, trace = await run_agent_with_trace(
                    question=question,
                    user_groups=user_groups,
                    vector_store=get_vector_store(),
                    schema_registry=get_schema_registry(),
                    metadata_store=get_metadata_store(),
                )
            span.strategy = trace.query_type or result.query_type or ""

            shown, _ = await _play_result(store, question, result.answer, result.citations, user_groups, [
                ("Kind of question", KINDS.get(span.strategy, span.strategy)), ("Passages used", trace.chunks_retrieved), ("Time", duration(trace.total_time))],
                steps=[{"step": s["step"], "time": s["time"], "detail": ""} for s in trace.steps])
            return HTMLResponse(shown)
        except Exception as e:
            span.status = "error"
            span.error = str(e)[:200]
            import traceback
            logging.getLogger(__name__).exception("Playground question failed")
            return HTMLResponse(_said(f"This went wrong: {e}", False))


@router.post("/api/documents/upload")
async def bulk_upload(
    request: Request,
    files: List[UploadFile] = File(...),
    acl_groups: str = Form(""),
    category: str = Form(""),
    dataset_id: int = Form(0),
    auto_categorize: str = Form(""),
    build_graph: str = Form(""),
):
    groups = _groups(_names(acl_groups))
    do_auto_cat = auto_categorize == "true"
    do_build_graph = build_graph == "true"

    # Without groups of its own, a document has its dataset's and follows them.
    from src.datasets.service import inherited_groups
    dataset = await get_metadata_store().get_dataset(dataset_id) if dataset_id > 0 else None
    inherited = inherited_groups(dataset, groups)
    groups = groups if inherited is None else inherited

    # Start the queue worker if not running
    await ingest_queue.start_worker(get_vector_store(), get_metadata_store())

    names = []
    for file in files:
        tmp_path = await save_upload(file)
        await ingest_queue.submit(
            get_metadata_store(), filename=file.filename, file_path=str(tmp_path), size=tmp_path.stat().st_size,
            acl_groups=groups, uploaded_by=_who(request),
            category=category, dataset_id=dataset_id,
            auto_categorize=do_auto_cat, build_graph=do_build_graph, inherited_groups=inherited,
        )
        names.append(file.filename or "")
    return HTMLResponse(_part("uploaded.html", names=names))


STEPS_OF_READING = {
    "parsing": "Reading the file", "categorizing": "Finding a category", "extracting_metadata": "Finding dates, names and subjects",
    "chunking": "Splitting into passages", "embedding": "Preparing the search", "storing": "Saving",
    "extracting_entities": "Adding to the knowledge graph"}


def _queue_context() -> dict:
    # A website that is finished leaves the list after five minutes.
    for done in [key for key, crawl in _active_crawls.items() if crawl["status"] == "complete" and time.time() - crawl["started_at"] > 300]:
        del _active_crawls[done]
    return {"jobs": ingest_queue.list_jobs(), "crawls": list(_active_crawls.values()), "steps": STEPS_OF_READING, "now": time.time()}


@router.get("/queue", response_class=HTMLResponse)
async def queue_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    broken_off = [u for u in await get_metadata_store().list_uploads() if u.state == "interrupted"]
    return templates.TemplateResponse(request, "queue.html", {"broken_off": broken_off, **_queue_context()})


@router.delete("/api/uploads/{job_id}")
async def dismiss_upload(job_id: str):
    await get_metadata_store().close_upload(job_id)
    return HTMLResponse("")


@router.get("/api/queue/status")
async def queue_status():
    return HTMLResponse(_part("queue_status.html", **_queue_context()))


async def _lacking_in_graph(docs) -> list[tuple]:
    """Documents that the graph lacks, or parts of them, and what is missing. Without those that are being worked on."""
    from src.ingestion.queue import TERMINAL
    from src.knowledge.graph_rag import incomplete_documents
    try:
        found = await incomplete_documents()
    except Exception as error:
        logger.warning("What the knowledge graph lacks can't be read: %s", error)
        raise HTTPException(status_code=503, detail="Which documents are incomplete can't be checked right now. Try again in a minute.")
    busy = {job.doc_id for job in ingest_queue.list_jobs() if job.step not in TERMINAL}
    return [(doc, found[doc.doc_id]) for doc in docs if doc.doc_id in found and doc.doc_id not in busy]


@router.get("/knowledge-graph", response_class=HTMLResponse)
async def knowledge_graph_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    from src.knowledge.graph_rag import load_graph_for_ui
    entities, relationships = await load_graph_for_ui()
    try:
        lacking = await _lacking_in_graph(await store.list_documents())
    except HTTPException:
        lacking = None
    return templates.TemplateResponse(request, "knowledge_graph.html", {
        "lacking": lacking,
        "entities": entities, "relationships": relationships, "datasets": await store.list_datasets(),
        "personas": await store.list_personas(active_only=True), "same": await store.list_merge_proposals()})


@router.post("/api/knowledge-graph/rebuild")
async def rebuild_knowledge_graph(request: Request, only: Literal["", "incomplete"] = ""):
    """Queue graph-only recovery for the current catalog, or for what is incomplete; source/index data are retained."""
    if ingest_queue.has_active_jobs():
        raise HTTPException(status_code=409, detail="Wait for current ingestion or graph rebuild jobs to finish")
    docs = await get_metadata_store().list_documents()
    if only:
        docs = [doc for doc, _ in await _lacking_in_graph(docs)]
    # Recheck after the database await so simultaneous requests cannot enqueue
    # two batches. Enqueue itself is synchronous and deduplicates active doc IDs.
    if ingest_queue.has_active_jobs():
        raise HTTPException(status_code=409, detail="Ingestion or a graph rebuild has just started")
    await ingest_queue.start_worker(get_vector_store(), get_metadata_store())
    job_ids = [ingest_queue.enqueue_graph_rebuild(doc, _who(request)) for doc in docs]
    return {"queued": len(job_ids), "job_ids": job_ids}


@router.get("/api/knowledge-graph/rebuild")
async def knowledge_graph_rebuild_status():
    from src.ingestion.queue import IngestStep
    jobs = []
    seen = set()
    for job in ingest_queue.list_jobs():
        if job.graph_only and job.doc_id not in seen:
            jobs.append(job)
            seen.add(job.doc_id)
    return {"running": any(j.step not in (IngestStep.COMPLETE, IngestStep.FAILED) for j in jobs),
            "jobs": [{"job_id": j.job_id, "filename": j.filename, "status": j.step.value,
                      "progress": j.progress, "error": j.error, "warnings": j.warnings}
                     for j in jobs]}


@router.get("/api/knowledge-graph/filtered")
async def knowledge_graph_filtered(groups: str = "", app_id: int = 0):
    """Return filtered graph data by persona ACL and/or dataset."""
    from fastapi.responses import JSONResponse

    store = get_metadata_store()
    if not groups:
        user_groups = ["ALL"]
    else:
        user_groups = await store.resolve_play_user_groups(groups)

    from src.knowledge.graph_rag import load_graph_for_ui
    entities, relationships = await load_graph_for_ui()

    no_persona_filter = "ALL" in user_groups or not groups
    no_app_filter = app_id == 0

    if no_persona_filter and no_app_filter:
        return JSONResponse({"entities": entities, "relationships": relationships})

    # Compute allowed entity sets for each active filter
    allowed = None

    if not no_persona_filter:
        from src.knowledge.graph_rag import _get_acl_allowed_entities
        acl_allowed = await _get_acl_allowed_entities(user_groups)
        if acl_allowed is not None:
            allowed = acl_allowed

    if not no_app_filter:
        from src.knowledge.graph_rag import _get_dataset_allowed_entities
        app_allowed = await asyncio.to_thread(_get_dataset_allowed_entities, app_id)
        if app_allowed is not None:
            if allowed is not None:
                allowed = allowed & app_allowed  # intersection
            else:
                allowed = app_allowed

    if allowed is None:
        return JSONResponse({"entities": entities, "relationships": relationships})

    filtered_entities = [e for e in entities if e["name"] in allowed]
    filtered_names = {e["name"] for e in filtered_entities}
    filtered_rels = [r for r in relationships
                     if r["source"] in filtered_names and r["target"] in filtered_names]

    return JSONResponse({"entities": filtered_entities, "relationships": filtered_rels})


@router.post("/api/knowledge-graph/merge/{proposal_id}/approve")
async def approve_merge(proposal_id: int):
    await get_metadata_store().approve_merge(proposal_id)
    return HTMLResponse(_part("decided.html", columns=5, text="Joined."))


@router.post("/api/knowledge-graph/merge/{proposal_id}/reject")
async def reject_merge(proposal_id: int):
    await get_metadata_store().reject_merge(proposal_id)
    return HTMLResponse(_part("decided.html", columns=5, text="Left apart."))


# ---- Playground personas ----

def _persona_html(persona, **editing) -> str:
    if not persona:
        return "<tr><td colspan='6'>This test person is no longer there. Reload the page.</td></tr>"
    return _part("persona.html", persona=persona, **({"editing": False} | editing))


async def _personas_html(store) -> str:
    return _part("personas.html", swapped=True, personas=await store.list_personas(active_only=False))


# ---- API applications & keys (service credentials) ----

async def _api_apps_context(store) -> dict:
    apps = await store.list_api_applications(active_only=False)
    return {"api_apps": apps, "api_keys_by_app": {app.id: await store.list_api_keys_for_app(app.id, include_revoked=True) for app in apps}}


async def _api_apps_panel_html(**how) -> str:
    return _part("api_apps.html", **await _api_apps_context(get_metadata_store()), **how)


@router.post("/api/api-apps/add")
async def api_app_add(
    name: str = Form(""),
    display_name: str = Form(""),
    description: str = Form(""),
):
    store = get_metadata_store()
    name = name.strip()
    if not name:
        return HTMLResponse(_said("The program needs a short name.", False))
    app = await store.add_api_application(
        name=name, display_name=display_name.strip(), description=description.strip()
    )
    if not app:
        return HTMLResponse(_said(f'Application "{name}" already exists, or its name has characters that aren\'t allowed.', False))
    from src.auth.api_key import reload_api_key_cache
    await reload_api_key_cache(store)
    return HTMLResponse(_said(f'Application "{app.name}" created.') + await _api_apps_panel_html(swapped=True))


@router.post("/api/api-apps/{app_id}/active")
async def api_app_set_active(app_id: int, active: str = Form("true")):
    store = get_metadata_store()
    await store.update_api_application(app_id, active=_is_on(active))
    from src.auth.api_key import reload_api_key_cache
    await reload_api_key_cache(store)
    return HTMLResponse(await _api_apps_panel_html())


@router.delete("/api/api-apps/{app_id}")
async def api_app_delete(app_id: int):
    store = get_metadata_store()
    await store.delete_api_application(app_id)
    from src.auth.api_key import reload_api_key_cache
    await reload_api_key_cache(store)
    return HTMLResponse(await _api_apps_panel_html())


@router.post("/api/api-apps/{app_id}/keys")
async def api_app_create_key(app_id: int, label: str = Form("")):
    store = get_metadata_store()
    app = await store.get_api_application(app_id)
    if not app:
        return HTMLResponse(_said("This program is no longer there. Reload the page.", False))
    from src.auth.api_key import generate_api_key, hash_api_key, key_prefix, reload_api_key_cache
    secret = generate_api_key()
    await store.add_api_key_record(
        application_id=app_id,
        key_hash=hash_api_key(secret),
        key_prefix=key_prefix(secret),
        label=label.strip(),
    )
    await reload_api_key_cache(store)
    keys = await store.list_api_keys_for_app(app_id, include_revoked=True)
    # The key itself is only shown here. The list of keys is brought up to date beside it.
    return HTMLResponse(_part("api_key_new.html", secret=secret) + _part("api_keys.html", app=app, keys=keys, swapped=True))


@router.post("/api/api-keys/{key_id}/revoke")
async def api_key_revoke(key_id: int):
    store = get_metadata_store()
    rec = await store.revoke_api_key(key_id)
    from src.auth.api_key import reload_api_key_cache
    await reload_api_key_cache(store)
    if not rec:
        return HTMLResponse("<tr><td colspan='6'>This key is no longer there. Reload the page.</td></tr>")
    return HTMLResponse(_part("api_key.html", key=rec))


def _chosen_groups(groups, extra_groups: str) -> list[str]:
    """The ticked groups, a list or one text depending on their number, and those that were typed."""
    if isinstance(groups, str):
        groups = [groups] if groups else []
    return _groups(list(dict.fromkeys([*groups, *_names(extra_groups)])))


@router.post("/api/personas/add")
async def persona_add(
    name: str = Form(""),
    display_name: str = Form(""),
    role: str = Form(""),
    groups: list[str] = Form(default=[]),
    extra_groups: str = Form(""),
):
    store = get_metadata_store()
    name = name.strip()
    if not name:
        return HTMLResponse(_said("The test person needs a name.", False))
    if await store.get_persona(name.strip().lower().replace(" ", "_")):
        return HTMLResponse(_said(f'There already is a test person "{name}".', False))
    persona = await store.add_persona(
        name=name,
        display_name=display_name.strip() or name,
        role=role.strip(),
        groups=_chosen_groups(groups, extra_groups),
        sort_order=100,
    )
    if not persona:
        return HTMLResponse(_said(f'The test person "{name}" could not be added.', False))
    return HTMLResponse(_said(f'Test person "{persona.name}" created.') + await _personas_html(store))


@router.get("/api/personas/{name}/edit")
async def persona_edit_form(name: str):
    store = get_metadata_store()
    persona = await store.get_persona(name)
    # The person may have groups that aren't in the list.
    names = list(dict.fromkeys([*await store.get_acl_group_names(), *(persona.groups or [])])) if persona else []
    return HTMLResponse(_persona_html(persona, editing=True, all_group_names=names, chosen_groups=persona.groups if persona else []))


@router.get("/api/personas/{name}/row")
async def persona_row(name: str):
    return HTMLResponse(_persona_html(await get_metadata_store().get_persona(name)))


@router.post("/api/personas/{name}/update")
async def persona_update(
    name: str,
    display_name: str = Form(""),
    role: str = Form(""),
    groups: list[str] = Form(default=[]),
    extra_groups: str = Form(""),
):
    return HTMLResponse(_persona_html(await get_metadata_store().update_persona(
        name,
        display_name=display_name.strip() or name,
        role=role.strip(),
        groups=_chosen_groups(groups, extra_groups),
    )))


@router.post("/api/personas/{name}/active")
async def persona_set_active(name: str, active: str = Form("true")):
    return HTMLResponse(_persona_html(await get_metadata_store().set_persona_active(name, _is_on(active))))


@router.delete("/api/personas/{name}")
async def persona_delete(name: str):
    store = get_metadata_store()
    await store.delete_persona(name)
    return HTMLResponse("")


@router.post("/api/personas/cover-uncovered")
async def persona_cover_uncovered(persona: str = Form("alice")):
    """Add all document ACL groups not held by any persona onto the given persona."""
    store = get_metadata_store()
    uncovered = await store.uncovered_document_groups()
    if not uncovered:
        return HTMLResponse(_said("Every group of the documents has a test person."))
    target = await store.get_persona(persona)
    if not target:
        return HTMLResponse(_said(f'There is no test person "{persona}".', False))
    merged = list(dict.fromkeys(list(target.groups or []) + uncovered))
    await store.update_persona(target.name, groups=merged)
    # Also register any orphan groups so checkboxes stay complete
    for g in uncovered:
        if not await store.get_acl_group(g):
            await store.add_acl_group(name=g, display_name=g.replace("_", " ").title(),
                                     description="Added while covering persona gaps")
    return HTMLResponse(_said(f"{target.name} now has {', '.join(uncovered)} too.") + await _personas_html(store))


@router.get("/settings")
async def settings_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    return RedirectResponse(url="/admin/settings/sign-on", status_code=307)


@router.get("/settings/{section}", response_class=HTMLResponse)
async def settings_section_page(request: Request, section: str):
    redirect = _require_login(request)
    if redirect:
        return redirect
    if section not in ("security", "models", "retrieval", "system", "maintenance", "answers", "advanced", "profiles", "my-documents", "branding", "sign-on", "groups"):
        raise HTTPException(status_code=404)
    ctx = {"settings": settings, "active": section}
    if section == "models":
        # What was saved, also if Sauron is still changing to it. The keys stay out of the page.
        from src.admin.settings_catalog import SECRET_FIELDS, configured_values
        values = configured_values()
        ctx["settings"] = {name: value for name, value in values.items() if name not in SECRET_FIELDS}
        ctx["saved_keys"] = {name for name in SECRET_FIELDS if values[name]}
    if section == "my-documents":
        from src.admin import my_documents_routes
        ctx |= await my_documents_routes.context(get_metadata_store(), saved="saved" in request.query_params)
    if section == "branding":
        from src.admin import branding_routes
        ctx |= branding_routes.context(saved="saved" in request.query_params)
    if section == "sign-on":
        from src.admin import sso_routes
        ctx |= await sso_routes.context(get_metadata_store(), request)
    if section == "groups":
        from src.admin import group_routes
        ctx |= await group_routes.context(get_metadata_store(), request)
    if section == "profiles":
        from src.admin.profile_routes import list_profiles
        ctx["profile_book"] = list_profiles()
    if section == "advanced":
        from src.admin.settings_catalog import settings_catalog
        ctx["catalog"] = settings_catalog()
    if section == "answers":
        from src.agent.synthesizer import get_system_prompt
        from src.admin.settings_catalog import settings_catalog
        ctx["diagram_fields"] = settings_catalog()["Inline diagrams"]
        ctx["resolved_prompt"] = get_system_prompt()
    if section == "security":
        store = get_metadata_store()
        groups = await store.list_acl_groups(active_only=False)
        personas = await store.list_personas(active_only=False)
        uncovered = await store.uncovered_document_groups()
        ctx.update({
            "personas": personas,
            "uncovered_groups": uncovered,
            "all_group_names": [g.name for g in groups if g.active],
            **await _api_apps_context(store),
        })
    return templates.TemplateResponse(request, f"settings_{section.replace('-', '_')}.html", ctx)



def _apply_settings_update(form) -> dict:
    from src.admin.settings_catalog import prepare_update, apply_live
    values = prepare_update(form)
    apply_live(values)
    return values


ABOUT_ACCESS = ("emergency_account", "wrong_passwords", "session_minutes", "control_panel_address", "access_log_days", "require_own_sign_in")


def _access_changes(values: dict) -> list[str]:
    """What a change of the settings means for the audit log. Passwords and keys stay out of it."""
    def shown(value):
        return {True: "on", False: "off", "": "nothing"}.get(value, value) if isinstance(value, (bool, str)) else value
    changes = [f"Changed “{settings.__class__.model_fields[name].title}” from {shown(getattr(settings, name))} to {shown(values[name])}"
               for name in ABOUT_ACCESS if values[name] != getattr(settings, name)]
    changes += [f"Changed the {what} of the emergency account" for name, what in (("admin_username", "user name"), ("admin_password", "password"))
                if values[name] != getattr(settings, name)]
    return changes


async def _why_not_without(request: Request) -> str:
    """The emergency account can go when somebody has shown that there is another way in."""
    if request.state.person.service_id == EMERGENCY:
        return "Sign in with your company account first. Then you can switch the emergency account off."
    return ""


@router.post("/api/settings")
async def save_settings(request: Request):
    from src.admin.at_once import follow
    from src.admin.settings_catalog import EMBEDDING_FIELDS, apply_live, configured_values, persist_settings, prepare_update
    from pydantic import ValidationError
    try:
        values = prepare_update(await request.form())
    except ValidationError as exc:
        # Do not include invalid submitted values, which may be credentials.
        fields = ", ".join(sorted({str(e["loc"][0]) for e in exc.errors()}))
        return HTMLResponse(_said(f"Not saved. Check the value of: {fields}.", False), status_code=422)
    except ValueError as exc:
        return HTMLResponse(_said(str(exc), False), status_code=422)
    if settings.emergency_account and not values["emergency_account"] and (problem := await _why_not_without(request)):
        return HTMLResponse(_said(problem, False), status_code=422)
    from src.admin import sso_routes
    required = values["require_own_sign_in"] != settings.require_own_sign_in
    if required and values["require_own_sign_in"] and (problem := await sso_routes.why_not_required(get_metadata_store())):
        return HTMLResponse(_said(problem, False), status_code=422)
    agents = getattr(request.app.state, "agents", None)
    if agents and values["mcp_path"] != settings.mcp_path and agents.taken(values["mcp_path"]):
        return HTMLResponse(_said(f"Not saved. {brand} needs {values['mcp_path']} itself. Choose another path for the interface for agents.", False), status_code=422)
    before = configured_values()
    if values["embedding_mode"] == "api" and any(values[name] != before[name] for name in EMBEDDING_FIELDS):
        try:
            await _ask_embedding_service(values)
        except Exception as error:
            return HTMLResponse(_said(f"Not saved. The embedding model {values['embedding_model_name']} doesn't work: {error}", False), status_code=422)
    changed = _access_changes(values)
    persist_settings(values)
    apply_live(values)
    for what in changed:
        await _record(request, what)
    if required:
        await get_metadata_store().end_page_access()  # these links name groups in the way that no longer counts
    if not settings.ssl_verify:
        from src.main import apply_ssl_verify_setting
        apply_ssl_verify_setting()
    note = " Changes are active."
    if await follow(request.app):
        note = (f" {brand} is changing to the embedding model {values['embedding_model_name']}. If the stored passages come from another "
                "one, it computes their numbers again. No document has to be uploaded again, but no questions can be answered until "
                "it is done. The page Models shows how far it is.")
    return HTMLResponse(_said("Settings saved." + note))


@router.get("/api/settings/embedding-status")
async def embedding_status():
    from src.ingestion.embedding_isolation import embedding_worker_status
    status = embedding_worker_status()
    return HTMLResponse(_part("embedding_status.html", status=status, last=status["last_request"]))


@router.get("/api/settings/index-status")
async def index_status():
    """Which model the stored vectors belong to, and how far it is if they are computed again."""
    from src.retrieval import index_model
    return HTMLResponse(_part("index_status.html", now=index_model.progress(), made=index_model.made_with(), chosen=_saved("embedding_model_name"),
                              files=index_model.users("files"), questions=index_model.users("questions")))


async def _model_choice(field: str, url: str, key: str, chosen: str, *, replace: str = "") -> HTMLResponse:
    """The models of a server to choose from. The current one stays chosen, unless it is ``replace``. If the
    server lists none, a name can be typed."""
    import requests as req
    models, problem = [], ""
    try:
        resp = await asyncio.to_thread(req.get, f"{url.strip().rstrip('/')}/models", headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=10, verify=settings.ssl_verify)
        resp.raise_for_status()
        models = [m["id"] for m in resp.json().get("data", [])]
        if models and chosen == replace:
            chosen = models[0]
        problem = "" if models else "This server lists no models."
    except Exception as e:
        problem = f"No list came back: {e}"
    return HTMLResponse(_part("model_choice.html", field=field, models=models, chosen=chosen, problem=problem))


@router.post("/api/settings/list-llm-models")
async def list_llm_models(vllm_base_url: str = Form(""), vllm_api_key: str = Form(""),
                          vllm_model_name: str = Form("")):
    return await _model_choice("vllm_model_name", vllm_base_url or settings.vllm_base_url,
                               vllm_api_key or settings.vllm_api_key, vllm_model_name or settings.vllm_model_name)


def _saved(name: str) -> str:
    """A setting as it was saved, also if Sauron is still changing to it."""
    from src.admin.settings_catalog import configured_values
    return configured_values()[name]


@router.post("/api/settings/list-embedding-models")
async def list_embedding_models(embedding_api_url: str = Form(""), embedding_model_name: str = Form(""), embedding_api_key: str = Form("")):
    return await _model_choice(
        "embedding_model_name", embedding_api_url or _saved("embedding_api_url"), embedding_api_key or _saved("embedding_api_key"),
        embedding_model_name or _saved("embedding_model_name"), replace=settings.embedding_model_name if settings.embedding_mode == "local" else "")


@router.post("/api/settings/list-rerank-models")
async def list_rerank_models(rerank_api_url: str = Form(""), rerank_api_model: str = Form(""), rerank_api_key: str = Form("")):
    return await _model_choice("rerank_api_model", rerank_api_url or settings.rerank_api_url, rerank_api_key or settings.rerank_api_key, rerank_api_model)


@router.post("/api/settings/reconcile")
async def run_reconciliation():
    import asyncio
    from src.knowledge.reconciler import reconcile_entities, get_reconciliation_status
    if not get_reconciliation_status().running:
        # Run in background so UI can poll for progress
        asyncio.create_task(reconcile_entities(get_metadata_store()))
        await asyncio.sleep(0)  # so that it has begun when the page asks
    return await reconcile_status()


@router.post("/api/settings/reconcile-stop")
async def stop_reconciliation_endpoint():
    from src.knowledge.reconciler import stop_reconciliation, get_reconciliation_status
    if get_reconciliation_status().running:
        stop_reconciliation()
    return await reconcile_status()


@router.get("/api/settings/reconcile-status")
async def reconcile_status():
    from src.knowledge.reconciler import get_reconciliation_status
    return HTMLResponse(_part("reconcile_status.html", status=get_reconciliation_status()))


@router.post("/api/settings/test-llm")
async def test_llm_connection(vllm_base_url: str = Form(""), vllm_api_key: str = Form(""),
                              vllm_model_name: str = Form("")):
    """Ask the chosen model a question. Listing models doesn't show that one answers."""
    from src.generation.llm_client import check_model
    url = vllm_base_url or settings.vllm_base_url
    key = vllm_api_key or settings.vllm_api_key
    model = vllm_model_name or settings.vllm_model_name
    started = time.monotonic()
    try:
        refused = await asyncio.to_thread(check_model, url, key, model)
    except Exception as e:
        return HTMLResponse(_said(f"{model} failed: {e}", False))
    note = f" It doesn't accept {', '.join(refused)}, so {brand} leaves that out." if refused else ""
    return HTMLResponse(_said(f"{model} answered in {time.monotonic() - started:.1f}s.{note}"))


# What a service is tried with. The second passage answers the question, the first only uses its words.
TRIAL = ("How do I restart the router?", ["The router was bought last year. Its invoice is in the archive.",
                                          "Hold the power button for ten seconds. The device then starts again."])


async def _ask_embedding_service(values: dict) -> int:
    """How many numbers the model on another server gives for a text. Raises if it doesn't work."""
    import requests
    from src.ingestion.embedder import MODEL_PREFIXES, ask_service, model_family
    url, model = values["embedding_api_url"], values["embedding_model_name"]
    prefix = values["embedding_query_prefix"] or MODEL_PREFIXES[model_family(model)]["query"]
    try:
        [vector] = await asyncio.to_thread(ask_service, [prefix + TRIAL[0]], url=url, model=model, key=values["embedding_api_key"], patience=15)
    except requests.exceptions.SSLError:
        raise  # says what is wrong with the certificate
    except requests.ConnectionError:
        raise ValueError(f"{url} can't be reached.") from None
    return len(vector)


@router.post("/api/settings/test-embedding")
async def test_embedding_connection(
    embedding_mode: str = Form(""), embedding_api_url: str = Form(""), embedding_model_name: str = Form(""),
    embedding_api_key: str = Form(""), embedding_query_prefix: str = Form(""),
):
    model_name = embedding_model_name or _saved("embedding_model_name")
    try:
        if (embedding_mode or _saved("embedding_mode")) == "api":
            dim = await _ask_embedding_service({
                "embedding_model_name": model_name, "embedding_query_prefix": embedding_query_prefix,
                "embedding_api_url": embedding_api_url or _saved("embedding_api_url"), "embedding_api_key": embedding_api_key or _saved("embedding_api_key")})
        else:
            from src.ingestion.embedding_model import load_embedding_model
            model = await asyncio.to_thread(load_embedding_model, model_name)
            dim = model.get_embedding_dimension() if hasattr(model, 'get_embedding_dimension') else model.get_sentence_embedding_dimension()
        return HTMLResponse(_said(f"{model_name} works. It gives {dim:,} numbers for a text."))
    except Exception as e:
        return HTMLResponse(_said(f"{model_name} failed: {e}", False))


@router.post("/api/settings/test-reranker")
async def test_reranker(rerank_api_url: str = Form(""), rerank_api_model: str = Form(""), rerank_api_key: str = Form("")):
    from src.retrieval import reranker
    model, started = rerank_api_model or settings.rerank_api_model, time.monotonic()
    try:
        wrong, right = await asyncio.to_thread(
            reranker.ask, *TRIAL, url=rerank_api_url or settings.rerank_api_url, model=model, key=rerank_api_key or settings.rerank_api_key)
    except Exception as e:
        return HTMLResponse(_said(f"{model or 'The reranker'} failed: {e}", False))
    if right <= wrong:
        return HTMLResponse(_said(f"{model} answered, but put the wrong passage first. Check that it is a reranker, and how it is set up on its server.", False))
    return HTMLResponse(_said(f"{model} works. It put the right passage first, in {time.monotonic() - started:.1f} s."))


@router.get("/api/settings/query-metrics")
async def query_metrics_dashboard():
    """What Sauron learned from questions. How they were answered is on the page Questions."""
    from collections import Counter
    from sqlalchemy import select
    from src.db.models import QueryFeedback, StrategyMemory
    async with get_metadata_store().session_factory() as session:
        seen = list((await session.execute(select(QueryFeedback))).scalars())
        ways = list((await session.execute(select(StrategyMemory))).scalars())
    return HTMLResponse(_part(
        "learned.html", documents=len({r.doc_id for r in seen}), questions=len({r.query_hash for r in seen}),
        cited=sum(r.was_cited for r in seen), fitting=sum(r.was_in_map_reduce and not r.was_cited for r in seen),
        other=sum(not r.was_in_map_reduce for r in seen), patterns=len({r.query_pattern for r in ways}),
        ways=Counter(KINDS.get(way, way) for r in ways if (way := r.query_type or r.strategy_used)).most_common()))


@router.post("/api/settings/purge-cache")
async def purge_query_cache():
    from src.retrieval.query_cache import cache_purge
    return HTMLResponse(_said(f"{_count(cache_purge(), 'earlier answer')} deleted."))


@router.get("/api/settings/cache-stats")
async def cache_stats():
    from src.retrieval.query_cache import cache_stats
    return HTMLResponse(f'{_count(cache_stats()["entries"], "answer")} kept')


@router.post("/api/settings/purge-knowledge-graph")
async def purge_knowledge_graph():
    """Delete all LightRAG knowledge graph data and reinitialize."""
    # Refuse while ingestion is in flight: a running pipeline holds the old
    # in-memory LightRAG instance and would re-flush its state into the
    # freshly-recreated directory, silently restoring the data we just deleted.
    if ingest_queue.has_active_jobs():
        return HTMLResponse(_said("Documents are being read, and that would bring the deleted graph back. Try again when the reading queue is empty.", False))
    from src.knowledge.graph_rag import hard_purge_lightrag
    await hard_purge_lightrag(reason="admin settings purge")
    return HTMLResponse(_said("Deleted. The graph grows again when documents are read again."))


@router.post("/api/settings/purge-orphan-chunks")
async def purge_orphan_chunks():
    """Delete LanceDB chunks whose doc_id has no metadata document row.

    Orphans arise when an ingestion is hard-killed (e.g. container stop) after
    chunks are written but before the metadata commit; the graceful failure
    path cleans these up automatically, but a SIGKILL cannot.
    """
    from src.admin.orphans import plan_orphan_purge

    # Cheap guard first: avoid reading the stores while ingestion is running.
    if ingest_queue.has_active_jobs():
        return HTMLResponse(_said("Documents are being read. Try again when the reading queue is empty.", False))

    store = get_metadata_store()
    docs = await store.list_documents()
    meta_ids = {d.doc_id for d in docs}
    vector_store = get_vector_store()
    try:
        tbl = vector_store.table.to_pandas()
    except Exception as e:
        return HTMLResponse(_said(f"The passages can't be read: {e}", False))
    if "doc_id" not in tbl.columns or len(tbl) == 0:
        return HTMLResponse(_said("There are no passages, so nothing was deleted."))

    status, orphan_ids = plan_orphan_purge(meta_ids, set(tbl["doc_id"].unique()), ingestion_active=False)
    if status == "refused_empty_metadata":
        return HTMLResponse(_said(f"Nothing was deleted: {brand} knows no documents, so every passage would count as a leftover.", False))
    if not orphan_ids:
        return HTMLResponse(_said("There are no leftovers."))

    deleted = 0
    for did in sorted(orphan_ids):
        deleted += int((tbl["doc_id"] == did).sum())
        vector_store.delete_by_doc_id(did)
    return HTMLResponse(_said(f"{_count(deleted, 'passage')} of {_count(len(orphan_ids), 'former document')} deleted."))


@router.post("/api/settings/purge-feedback")
async def purge_feedback():
    """Forget which documents and which ways of searching helped."""
    from src.db.models import QueryFeedback, QueryMetrics, StrategyMemory
    from sqlalchemy import delete
    store = get_metadata_store()
    async with store.session_factory() as session:
        for table in (QueryFeedback, QueryMetrics, StrategyMemory):
            await session.execute(delete(table))
        await session.commit()
    return HTMLResponse(_said("Forgotten. The list of questions is unchanged."), headers={"HX-Trigger": "forgotten"})


@router.post("/api/settings/backfill-metadata")
async def backfill_metadata():
    """Re-extract metadata for all documents missing metadata_tags."""
    import asyncio

    store = get_metadata_store()
    docs = await store.list_documents()
    def _needs_metadata(doc):
        meta = getattr(doc, 'metadata_tags', None)
        if not meta:
            return True
        if isinstance(meta, dict) and not meta.get("summary"):
            return True
        return False
    missing = [d for d in docs if _needs_metadata(d)]

    if not missing:
        return HTMLResponse(_said("Nothing is missing."))

    async def _backfill():
        from src.ingestion.metadata_extractor import extract_metadata
        from src.ingestion.embedder import embed_texts
        vs = get_vector_store()
        from src.retrieval import index_model
        from src.retrieval.models import ChunkMetadata
        from src.datasets.service import align_passages

        for i, doc in enumerate(missing):
            try:
                # Reconstruct text from large chunks
                chunks = vs.get_chunks_by_doc(doc.doc_id, limit=200, tier="large")
                if not chunks:
                    chunks = vs.get_chunks_by_doc(doc.doc_id, limit=200)
                if not chunks:
                    continue
                text = "\n\n".join(c.text for c in chunks)

                metadata = await asyncio.to_thread(extract_metadata, text, doc.filename)
                summary = metadata.get("summary", "")

                await store.update_document(doc.doc_id, summary=summary, metadata_tags=metadata)

                # Embed and store summary vector
                if summary:
                    doc_context = f"Document: {doc.filename} (type: {doc.doc_type}, category: {doc.category})\nSummary: {summary}"
                    meta = ChunkMetadata(
                        doc_id=doc.doc_id, filename=doc.filename, doc_type=doc.doc_type,
                        chunk_index=-1, start_char=0, acl_groups=doc.acl_groups,
                        category=doc.category, chunk_size_tier="summary",
                    )
                    await index_model.until_ready()
                    with index_model.used_by("files"):
                        vectors = await asyncio.to_thread(embed_texts, [doc_context])
                        await asyncio.to_thread(vs.upsert, texts=[doc_context], vectors=vectors, metadatas=[meta])
                        await align_passages(store, vs, doc.doc_id)
            except Exception as e:
                logging.getLogger(__name__).warning(f"Backfill failed for {doc.filename}: {e}")

    asyncio.create_task(_backfill())
    return HTMLResponse(_said(f"Looking through {_count(len(missing), 'document')}. This goes on in the background."))


# ============================================================
# Backup & Restore
# ============================================================

_backup_status = {"state": "idle", "message": ""}  # idle | running | done | error


@router.post("/api/backup/create")
async def create_backup():
    """Create a tar.gz backup of all data + .env config."""
    import asyncio

    from src.figures.storage import writes_active
    from src.ingestion.queue import ingest_queue
    if writes_active() or ingest_queue.has_active_jobs():
        return HTMLResponse(_said("Documents are being read. Try again when the reading queue is empty.", False), status_code=409)
    if _backup_status["state"] == "running":
        return HTMLResponse(_escape_html(_backup_status["message"]))

    _backup_status["state"] = "running"
    _backup_status["message"] = "Starting…"

    async def _run_backup():
        import tarfile, time as _time

        backup_dir = Path("backups")
        backup_dir.mkdir(exist_ok=True)
        timestamp = _time.strftime("%Y%m%d-%H%M%S")
        backup_name = f"sauron-backup-{timestamp}.tar.gz"
        backup_path = backup_dir / backup_name

        try:
            if writes_active() or ingest_queue.has_active_jobs():
                raise RuntimeError("documents began to be read. Try again when the reading queue is empty.")
            data_dir = Path("data")

            # Skip temp/unnecessary files
            skip_dirs = {"_transactions", ".staging", "extraction"}
            skip_names = {".DS_Store"}
            skip_suffixes = {".wal", ".shm", "-wal", "-shm", "-journal", ".tmp"}

            def should_skip(p):
                if p.name in skip_names:
                    return True
                if any(p.name.endswith(s) for s in skip_suffixes):
                    return True
                if any(part in skip_dirs for part in p.parts):
                    return True
                return False

            # Count files for progress
            all_files = [f for f in data_dir.rglob("*") if not should_skip(f)] if data_dir.exists() else []
            total = len(all_files) + 1  # +1 for .env
            _backup_status["message"] = f"0 of {total} files…"

            with tarfile.open(str(backup_path), "w:gz") as tar:
                if data_dir.exists():
                    count = 0
                    for f in all_files:
                        from src.admin.backup import add_backup_file
                        add_backup_file(tar, f)
                        count += 1
                        if count % 100 == 0:
                            _backup_status["message"] = f"{count} of {total} files…"

                env_file = Path(".env")
                if env_file.exists():
                    tar.add(str(env_file), arcname=".env")

            size_mb = backup_path.stat().st_size / (1024 * 1024)
            _backup_status["state"] = "done"
            _backup_status["message"] = f"{backup_name} is ready ({size_mb:.1f} MB)."
        except Exception as e:
            _backup_status["state"] = "error"
            _backup_status["message"] = f"The backup failed: {e}"

    asyncio.create_task(_run_backup())
    return HTMLResponse(_escape_html(_backup_status["message"]))


@router.get("/api/backup/status")
async def backup_status():
    """What the backup does. Nothing new is 204, so what the page says already stays."""
    state, message = _backup_status["state"], _backup_status["message"]
    if state == "idle":
        return Response(status_code=204)
    if state in ("done", "error"):
        _backup_status["state"] = "idle"
    return HTMLResponse(_escape_html(message) if state == "running" else _said(message, state == "done"))


@router.get("/api/backup/list")
async def list_backups():
    """List available backups."""
    files = sorted(Path("backups").glob("sauron-backup-*.tar.gz"), reverse=True)
    return HTMLResponse(_part("backups.html", backups=[(b.name, f"{b.stat().st_size / (1024 * 1024):.1f} MB") for b in files]))


@router.get("/api/backup/download/{filename}")
async def download_backup(filename: str):
    """Download a backup file."""
    from fastapi.responses import FileResponse
    import re

    # Sanitize filename
    if not re.match(r'^sauron-backup-[\d-]+\.tar\.gz$', filename):
        return HTMLResponse(_said("This is not the name of a backup.", False), status_code=400)

    backup_path = Path("backups") / filename
    if not backup_path.exists():
        return HTMLResponse(_said("This backup is no longer there.", False), status_code=404)

    return FileResponse(
        str(backup_path),
        media_type="application/gzip",
        filename=filename,
    )


@router.post("/api/backup/delete/{filename}")
async def delete_backup(filename: str):
    """Delete a backup file."""
    import re

    if not re.match(r'^sauron-backup-[\d-]+\.tar\.gz$', filename):
        return HTMLResponse(_said("This is not the name of a backup.", False), status_code=400)

    backup_path = Path("backups") / filename
    if backup_path.exists():
        backup_path.unlink()

    # Return updated list
    return await list_backups()


@router.post("/api/backup/restore")
async def restore_backup(backup_file: UploadFile = File(...)):
    """Restore from an uploaded backup tar.gz file."""
    import tarfile, shutil, io

    try:
        contents = await backup_file.read()
        tar_bytes = io.BytesIO(contents)

        with tarfile.open(fileobj=tar_bytes, mode="r:gz") as tar:
            # Validate: must contain data/ directory
            members = tar.getnames()
            if not any(m.startswith("data/") or m == "data" for m in members):
                return HTMLResponse(_said(f"This file is not a backup of {brand}. Nothing was changed.", False))

            # Safety: reject paths that escape the current directory
            for m in members:
                if m.startswith("/") or ".." in m:
                    return HTMLResponse(_said(f"This backup would write outside of {brand} ({m}). Nothing was changed.", False))

            # Back up current data before overwriting
            data_dir = Path("data")
            data_bak = Path("data.pre-restore")
            if data_dir.exists():
                if data_bak.exists():
                    shutil.rmtree(str(data_bak))
                shutil.copytree(str(data_dir), str(data_bak))

            # Extract
            tar.extractall(".")

        size_mb = len(contents) / (1024 * 1024)
        return HTMLResponse(_said(f"{backup_file.filename} ({size_mb:.1f} MB) was restored. Restart {brand} now. The data of before is in data.pre-restore."))
    except Exception as e:
        return HTMLResponse(_said(f"The backup was not restored: {e}", False))


# Nested router inherits the parent admin authentication/origin dependencies.
from src.admin.profile_routes import router as answer_profile_router
router.include_router(answer_profile_router)
from src.admin.dataset_routes import router as dataset_router
router.include_router(dataset_router)
from src.admin.my_documents_routes import router as my_documents_router
router.include_router(my_documents_router)
from src.admin.branding_routes import router as branding_router
router.include_router(branding_router)
router.include_router(sign_in_routes.router)
from src.admin.sso_routes import router as sso_router
router.include_router(sso_router)
from src.admin.group_routes import router as group_router
router.include_router(group_router)
from src.admin.overview_routes import router as overview_router
router.include_router(overview_router)
from src.admin.widget_routes import router as widget_router
router.include_router(widget_router)


@router.get("/diagrams", response_class=HTMLResponse)
async def diagrams_page(request: Request):
    return templates.TemplateResponse(request, "diagrams.html", {})


@router.post("/api/settings/reasoning-capability")
def check_reasoning_capability(vllm_base_url: str = Form(""), vllm_model_name: str = Form(""),
                               llm_reasoning_adapter: str = Form("auto")):
    from src.generation.reasoning import reasoning_capability, ReasoningConfigurationError
    try:
        cap = reasoning_capability(vllm_base_url, vllm_model_name, llm_reasoning_adapter)
        default = cap['default_enabled']
        detail = cap['detail']
        if default is not None:
            detail += ' Provider default: ' + ('enabled.' if default else 'disabled.')
        if cap['mandatory']:
            detail += ' Reasoning is mandatory; Disable is unavailable.'
        return HTMLResponse(_said(detail, bool(cap['supported'])))
    except ReasoningConfigurationError as exc:
        return HTMLResponse(_said(str(exc), False))
