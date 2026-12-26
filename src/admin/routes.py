from src.citations import render_citations
import asyncio
import hashlib
import json
import logging
import secrets
import tempfile
import time
from html import escape as escape_html
from pathlib import Path
from typing import List
from fastapi import APIRouter, Request, Form, UploadFile, File, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from src.api.routes_ingest import get_metadata_store, get_vector_store, get_schema_registry
from src.config import settings
from src.ingestion.queue import ingest_queue
from src.ingestion.uploads import save_upload

async def _require_admin_api(request: Request):
    if request.url.path.startswith("/admin/api/"):
        if not _is_authenticated(request):
            raise HTTPException(status_code=401, detail="Admin login required")
        from src.auth.http import _same_origin
        origin = request.headers.get("origin")
        if origin and not _same_origin(origin, str(request.url)):
            raise HTTPException(status_code=403, detail="Admin requests must use the same origin")


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(_require_admin_api)])
TEMPLATE_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

# Session management — simple signed cookie
_session_secret = secrets.token_hex(32)
_active_sessions: set[str] = set()


def _create_session() -> str:
    token = secrets.token_hex(32)
    _active_sessions.add(token)
    return token


def _is_authenticated(request: Request) -> bool:
    token = request.cookies.get("sauron_session", "")
    return token in _active_sessions


def _require_login(request: Request):
    """Check if request is authenticated, redirect to login if not."""
    if not _is_authenticated(request):
        return RedirectResponse(url="/admin/login", status_code=302)
    return None


def _citation_html(c, ordinal):
    from html import escape
    from src.citations import citation_label, citation_url
    name = escape(citation_label(c))
    url = citation_url(c)
    if url:
        name = f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{name}</a>'
    snippet = escape(c.get("snippet", ""))
    return (f'<div class="citation-card" id="citation-{ordinal}" tabindex="-1"><span class="filename">{name}</span>'
            f'<details><summary>View supporting passage</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere;">{snippet}</pre></details></div>')


def _format_structured_lookup(trace: dict) -> str:
    """Render a StructuredLookupTrace dict as playground step-detail HTML.
    Shared by the live-polling and final-trace render paths."""
    import html as _h, json as _json
    if not trace:
        return "<em>No structured lookup</em>"
    gate = trace.get("gate")
    parts = [f"<strong>Decision:</strong> {_h.escape(str(trace.get('query_type', '')))} → "
             + ("gate ran" if gate else "no gate (analytical)")]
    if gate:
        rows = "".join(
            f"<div>{_h.escape(str(t))} &nbsp; {float(score):.2f} {'&#10003;' if passed else '&#10007;'}</div>"
            for t, score, passed in gate)
        parts.append(f"<strong>Tables:</strong>{rows}")
    sql = trace.get("sql", "")
    if sql:
        parts.append("<strong>SQL:</strong><pre style=\"white-space:pre-wrap; background:#0f172a; "
                     f"padding:0.5rem; border-radius:4px;\">{_h.escape(sql)}</pre>")
    status = trace.get("status", "ran")
    if status == "skipped":
        note = " (used document search instead)" if trace.get("fell_back") else ""
        parts.append(f"<strong>Result:</strong> skipped — {_h.escape(trace.get('skip_reason', ''))}{note}")
    elif status == "error":
        fb = " (fell back to map-reduce)" if trace.get("fell_back") else ""
        parts.append(f"<strong>Result:</strong> error — {_h.escape(trace.get('error', ''))}{fb}")
    else:
        rc = trace.get("row_count", 0)
        if not rc:
            parts.append("<strong>Result:</strong> 0 rows (filter matched nothing)")
        else:
            sample = _h.escape(_json.dumps(trace.get("sample_rows", []), indent=2, default=str))
            parts.append(
                f"<strong>Result:</strong> {rc} rows"
                "<details style=\"margin-top:0.3rem;\"><summary style=\"cursor:pointer;\">view sample</summary>"
                f"<pre style=\"white-space:pre-wrap; background:#0f172a; padding:0.5rem; border-radius:4px;\">{sample}</pre></details>")
    return "<br>".join(parts)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@router.post("/login")
async def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    if username == settings.admin_username and password == settings.admin_password:
        token = _create_session()
        response = RedirectResponse(url="/admin/", status_code=302)
        response.set_cookie("sauron_session", token, httponly=True, samesite="lax", max_age=86400)
        return response
    return templates.TemplateResponse(request, "login.html", {"error": "Invalid username or password"})


@router.get("/logout")
async def logout(request: Request):
    token = request.cookies.get("sauron_session", "")
    _active_sessions.discard(token)
    response = RedirectResponse(url="/admin/login", status_code=302)
    response.delete_cookie("sauron_session")
    return response

@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    docs = await store.list_documents()
    categories = await store.list_categories()
    proposals = await store.list_proposals(status="pending")
    # Quick stats — avoid slow table scans on every page load
    entity_count = 0
    vector_count = 0
    try:
        from pathlib import Path
        kg_file = Path("data/lightrag/kv_store_full_entities.json")
        if kg_file.exists():
            entity_count = kg_file.stat().st_size // 50  # rough estimate from file size
    except Exception:
        pass
    try:
        vs = get_vector_store()
        vector_count = vs.table.count_rows()
    except Exception:
        pass

    activity = []
    activity_error = False
    try:
        from src.audit.activity import format_activity_row
        rows = await store.list_recent_query_activity(10)
        activity = [format_activity_row(r) for r in rows]
    except Exception:
        activity_error = True

    return templates.TemplateResponse(request, "dashboard.html", {
        "doc_count": len(docs), "category_count": len(categories),
        "pending_proposals": len(proposals), "entity_count": entity_count,
        "vector_count": vector_count,
        "activity": activity, "activity_error": activity_error,
    })

@router.get("/documents", response_class=HTMLResponse)
async def documents_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    docs = await store.list_documents()
    apps = await store.list_datasets()
    app_map = {a.id: a.name for a in apps}
    for doc in docs:
        doc._app_name = app_map.get(getattr(doc, 'dataset_id', 0), "")
    return templates.TemplateResponse(request, "documents.html", {"documents": docs, "datasets": apps})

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

@router.get("/datasets", response_class=HTMLResponse)
async def datasets_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    apps = await store.list_datasets(active_only=False)
    # Count docs per app
    docs = await store.list_documents(None)
    for app in apps:
        app.doc_count = sum(1 for d in docs if getattr(d, 'dataset_id', 0) == app.id)
    return templates.TemplateResponse(request, "datasets.html", {"datasets": apps})


@router.post("/api/datasets/create")
async def create_dataset(
    name: str = Form(""), slug: str = Form(""),
    description: str = Form(""), default_acl_groups: str = Form(""),
):
    if not name.strip() or not slug.strip():
        return HTMLResponse('<span class="status-err">Name and slug are required.</span>')

    slug_clean = slug.strip().lower().replace(" ", "-")
    acl = [g.strip() for g in default_acl_groups.split(",") if g.strip()]

    store = get_metadata_store()
    result = await store.add_dataset(
        name=name.strip(), slug=slug_clean, description=description.strip(),
        default_acl_groups=acl,
    )
    if result is None:
        return HTMLResponse(f'<span class="status-err">Slug "{slug_clean}" already exists.</span>')
    return HTMLResponse(f'<span class="status-ok">Dataset "{name}" created. Reload to see it.</span>')


@router.delete("/api/datasets/{app_id}")
async def deactivate_dataset(app_id: int):
    store = get_metadata_store()
    app = await store.get_dataset(app_id)
    if app:
        from sqlalchemy import update as sql_update
        from src.db.models import Dataset
        async with store.session_factory() as session:
            await session.execute(sql_update(Dataset).where(Dataset.id == app_id).values(active=False))
            await session.commit()
    return HTMLResponse(f'<tr><td colspan="7" style="color:#6b7280;">Deactivated</td></tr>')


@router.get("/connectors", response_class=HTMLResponse)
async def connectors_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    store = get_metadata_store()
    connectors = await store.list_web_connectors(active_only=False)
    apps = await store.list_datasets()
    return templates.TemplateResponse(request, "connectors.html", {"connectors": connectors, "datasets": apps, "active": "connectors"})


@router.post("/api/connectors/create")
async def create_connector(
    name: str = Form(""), base_url: str = Form(""),
    dataset_id: int = Form(0), category: str = Form(""),
    acl_groups: str = Form(""), crawl_depth: int = Form(1),
    url_pattern: str = Form(""), max_pages: int = Form(100),
    additional_urls: str = Form(""), download_file_types: str = Form(""),
):
    if not name.strip() or not base_url.strip():
        return HTMLResponse('<span class="status-err">Name and URL are required.</span>')

    groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
    extra_urls = [u.strip() for u in additional_urls.split("\n") if u.strip()]
    dl_types = [t.strip().lstrip(".") for t in download_file_types.split(",") if t.strip()]
    store = get_metadata_store()

    # Inherit ACL from dataset if not specified
    if not groups and dataset_id > 0:
        app = await store.get_dataset(dataset_id)
        if app and app.default_acl_groups:
            groups = app.default_acl_groups

    conn = await store.add_web_connector(
        name=name.strip(), base_url=base_url.strip(),
        dataset_id=dataset_id, category=category.strip(),
        acl_groups=groups, crawl_depth=crawl_depth,
        url_pattern=url_pattern.strip(), max_pages=max_pages,
        additional_urls=extra_urls, download_file_types=dl_types,
    )
    return HTMLResponse(f'<span class="status-ok">Connector "{name}" created. Reload to see it.</span>')


@router.post("/api/connectors/{connector_id}/update")
async def update_connector(
    connector_id: int,
    name: str = Form(""), base_url: str = Form(""),
    dataset_id: int = Form(0), category: str = Form(""),
    acl_groups: str = Form(""), crawl_depth: int = Form(1),
    url_pattern: str = Form(""), max_pages: int = Form(100),
    additional_urls: str = Form(""), download_file_types: str = Form(""),
):
    if not name.strip() or not base_url.strip():
        return HTMLResponse('<span class="status-err">Name and URL are required.</span>')

    groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
    extra_urls = [u.strip() for u in additional_urls.split("\n") if u.strip()]
    dl_types = [t.strip().lstrip(".") for t in download_file_types.split(",") if t.strip()]
    store = get_metadata_store()

    if not groups and dataset_id > 0:
        app = await store.get_dataset(dataset_id)
        if app and app.default_acl_groups:
            groups = app.default_acl_groups

    await store.update_web_connector(
        connector_id,
        name=name.strip(), base_url=base_url.strip(),
        dataset_id=dataset_id, category=category.strip(),
        acl_groups=groups, crawl_depth=crawl_depth,
        url_pattern=url_pattern.strip(), max_pages=max_pages,
        additional_urls=extra_urls, download_file_types=dl_types,
    )
    return HTMLResponse(f'<span class="status-ok">Connector "{name}" updated. Reload to see changes.</span>')


_active_crawls: dict = {}  # connector_id -> {name, status, pages_found, pages_ingested, errors, started_at}


@router.post("/api/connectors/{connector_id}/crawl")
async def crawl_connector_now(connector_id: int):
    import asyncio, time
    store = get_metadata_store()
    conn = await store.get_web_connector(connector_id)
    if not conn:
        return HTMLResponse('<span class="status-err">Connector not found.</span>')

    if connector_id in _active_crawls and _active_crawls[connector_id]["status"] == "crawling":
        return HTMLResponse('<span style="color:#f59e0b;">Already crawling.</span>')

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
        logger_name = logging.getLogger(__name__)
        logger_name.info(f"Crawl complete: {result}")

    asyncio.create_task(_run_crawl())
    return HTMLResponse('<span style="color:#2563eb;">Crawling... check Queue for progress.</span>')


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
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return templates.TemplateResponse(request, "audit.html", {"entries": entries, "active": "audit"})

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


@router.post("/api/proposals/{proposal_id}/approve")
async def approve_proposal(proposal_id: int):
    store = get_metadata_store()
    await store.approve_proposal(proposal_id, approved_by="admin")
    recategorized = await _recategorize_uncategorized(store)
    extra = f" Re-categorized {recategorized} document(s)." if recategorized else ""
    return HTMLResponse(f"<tr><td colspan='6'>Approved.{extra}</td></tr>")

@router.post("/api/proposals/{proposal_id}/reject")
async def reject_proposal(proposal_id: int):
    store = get_metadata_store()
    await store.reject_proposal(proposal_id, rejected_by="admin")
    return HTMLResponse("<tr><td colspan='6'>Rejected</td></tr>")

@router.post("/api/categories/add")
async def add_category(
    name: str = Form(""),
    description: str = Form(""),
    acl_groups: str = Form(""),
    routing_keywords: str = Form(""),
    grs_number: str = Form(""),
):
    if not name.strip():
        return HTMLResponse('<span class="status-err">Category name is required.</span>')
    store = get_metadata_store()
    existing = await store.get_category(name.strip())
    if existing:
        return HTMLResponse(f'<span class="status-err">Category "{name}" already exists.</span>')
    groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
    keywords = [k.strip() for k in routing_keywords.split(",") if k.strip()]
    await store.add_category(name=name.strip(), description=description.strip(), acl_groups=groups, routing_keywords=keywords, grs_number=grs_number.strip())
    recategorized = await _recategorize_uncategorized(store)
    extra = f" Re-categorized {recategorized} uncategorized document(s)." if recategorized else ""
    return HTMLResponse(f'<span class="status-ok">Category "{name}" created.{extra} Reload to see it in the table.</span>')


@router.get("/api/categories/{name}/edit")
async def edit_category_form(name: str):
    store = get_metadata_store()
    cat = await store.get_category(name)
    if not cat:
        return HTMLResponse("<tr><td colspan='6'>Category not found</td></tr>")
    acl = ", ".join(cat.acl_groups) if cat.acl_groups else ""
    keywords = ", ".join(cat.routing_keywords) if cat.routing_keywords else ""
    grs = getattr(cat, "grs_number", "") or ""
    return HTMLResponse(f"""<tr id="cat-row-{name}">
        <form hx-post="/admin/api/categories/{name}/update" hx-target="#cat-row-{name}" hx-swap="outerHTML">
        <td><strong>{name}</strong></td>
        <td><input type="text" name="description" value="{cat.description}" style="width:100%;"></td>
        <td><input type="text" name="grs_number" value="{grs}" style="width:60px;"></td>
        <td><input type="text" name="acl_groups" value="{acl}" style="width:100%;"></td>
        <td><input type="text" name="routing_keywords" value="{keywords}" style="width:100%;"></td>
        <td>
            <button type="submit">Save</button>
            <button type="button" class="secondary" onclick="location.reload()">Cancel</button>
        </td>
        </form>
    </tr>""")


@router.post("/api/categories/{name}/update")
async def update_category(
    name: str,
    description: str = Form(""),
    grs_number: str = Form(""),
    acl_groups: str = Form(""),
    routing_keywords: str = Form(""),
):
    store = get_metadata_store()
    from sqlalchemy import select
    from src.db.models import Category
    async with store.session_factory() as session:
        result = await session.execute(select(Category).where(Category.name == name))
        cat = result.scalar_one_or_none()
        if not cat:
            return HTMLResponse(f"<tr><td colspan='6'>Category '{name}' not found</td></tr>")
        cat.description = description.strip()
        cat.grs_number = grs_number.strip()
        cat.acl_groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
        cat.routing_keywords = [k.strip() for k in routing_keywords.split(",") if k.strip()]
        await session.commit()

    # Return the updated read-only row
    acl_display = ", ".join(cat.acl_groups)
    kw_display = ", ".join(cat.routing_keywords)
    return HTMLResponse(f"""<tr id="cat-row-{name}">
        <td>{name}</td>
        <td>{cat.description}</td>
        <td>{cat.grs_number or '-'}</td>
        <td>{acl_display}</td>
        <td>{kw_display}</td>
        <td>
            <button hx-get="/admin/api/categories/{name}/edit" hx-target="#cat-row-{name}" hx-swap="outerHTML">Edit</button>
            <button class="danger" hx-delete="/admin/api/categories/{name}" hx-confirm="Delete '{name}'?" hx-target="closest tr" hx-swap="outerHTML">Delete</button>
        </td>
    </tr>""")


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
async def create_hint_route(body: dict):
    hid = await create_hint_impl(
        scope_type=body["scope_type"], scope_value=body["scope_value"],
        hint_type=body["hint_type"], target_column=body.get("target_column"),
        payload=body.get("payload") or {}, provenance=body.get("provenance", "curated"),
        confidence=body.get("confidence", 1.0), created_by=body.get("created_by", "admin"))
    return {"id": hid}


@router.post("/api/hints/bulk")
async def bulk_import_hints_route(body: dict):
    return {"imported": await bulk_import_hints_impl(body.get("hints", []),
                                                     created_by=body.get("created_by", "admin"))}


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


@router.get("/api/documents/{doc_id}/edit")
async def edit_document_form(doc_id: str):
    store = get_metadata_store()
    doc = await store.get_document(doc_id)
    if not doc:
        return HTMLResponse('<span class="status-err">Document not found</span>')
    cats = await store.list_categories()
    cat_options = "".join(
        f'<option value="{c.name}" {"selected" if c.name == doc.category else ""}>{c.name}</option>'
        for c in cats
    )
    cat_options = f'<option value="uncategorized" {"selected" if doc.category == "uncategorized" else ""}>uncategorized</option>' + cat_options
    acl_str = ", ".join(doc.acl_groups) if doc.acl_groups else ""
    return HTMLResponse(f"""<tr>
        <td>{doc.filename}</td><td>{doc.doc_type}</td>
        <td><select name="category" form="edit-{doc_id}">{cat_options}</select></td>
        <td><input type="text" name="acl_groups" form="edit-{doc_id}" value="{acl_str}" placeholder="group1, group2" style="width:100%;"></td>
        <td>{doc.chunk_count}</td><td>{doc.uploaded_by}</td>
        <td>
            <form id="edit-{doc_id}" hx-put="/admin/api/documents/{doc_id}" hx-target="closest tr" hx-swap="outerHTML" style="display:inline;">
                <button type="submit" class="small">Save</button>
            </form>
            <button class="small" hx-get="/admin/api/documents/{doc_id}/row" hx-target="closest tr" hx-swap="outerHTML">Cancel</button>
        </td>
    </tr>""")


@router.get("/api/documents/{doc_id}/row")
async def document_row(doc_id: str):
    store = get_metadata_store()
    doc = await store.get_document(doc_id)
    if not doc:
        return HTMLResponse("")
    acl = ", ".join(doc.acl_groups) if doc.acl_groups else ""
    return HTMLResponse(f"""<tr>
        <td>{doc.filename}</td><td>{doc.doc_type}</td>
        <td>{doc.category or "uncategorized"}</td>
        <td>{acl}</td>
        <td>{doc.chunk_count}</td><td>{doc.uploaded_by}</td>
        <td>
            <button class="small" hx-get="/admin/api/documents/{doc_id}/edit" hx-target="closest tr" hx-swap="outerHTML">Edit</button>
            <button class="danger small" hx-delete="/admin/api/documents/{doc_id}" hx-confirm="Delete this document?" hx-target="closest tr" hx-swap="outerHTML">Delete</button>
        </td>
    </tr>""")


_document_edit_lock = asyncio.Lock()


@router.put("/api/documents/{doc_id}")
async def update_document(doc_id: str, category: str = Form(""), acl_groups: str = Form("")):
    store = get_metadata_store()
    groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
    async with _document_edit_lock:
        doc = await store.get_document(doc_id)
        if doc is None:
            raise HTTPException(status_code=404, detail="Document not found")
        vector_store = get_vector_store()
        # Narrow first: an interrupted edit cannot leave revoked groups in the
        # vector index. Startup reconciliation repairs any interrupted grant.
        intersection = sorted(set(doc.acl_groups or []).intersection(groups))
        try:
            await asyncio.to_thread(vector_store.synchronize_document_acl, doc_id, intersection)
            await store.update_document(doc_id, category=category or "uncategorized", acl_groups=groups)
            await asyncio.to_thread(vector_store.synchronize_document_acl, doc_id, groups)
        except Exception:
            logging.getLogger(__name__).exception("Document permission synchronization failed for %s", doc_id)
            raise HTTPException(status_code=503, detail="Document permission update did not finish. Retry saving the document.")
        doc = await store.get_document(doc_id)
    acl = ", ".join(doc.acl_groups) if doc.acl_groups else ""
    return HTMLResponse(f"""<tr class="upload-ok">
        <td>{doc.filename}</td><td>{doc.doc_type}</td>
        <td>{doc.category or "uncategorized"}</td>
        <td>{acl}</td>
        <td>{doc.chunk_count}</td><td>{doc.uploaded_by}</td>
        <td>
            <button class="small" hx-get="/admin/api/documents/{doc_id}/edit" hx-target="closest tr" hx-swap="outerHTML">Edit</button>
            <button class="danger small" hx-delete="/admin/api/documents/{doc_id}" hx-confirm="Delete this document?" hx-target="closest tr" hx-swap="outerHTML">Delete</button>
        </td>
    </tr>""")


@router.delete("/api/documents/{doc_id}")
async def delete_document(doc_id: str):
    store = get_metadata_store()
    await store.delete_document(doc_id)
    await store.delete_entities_for_doc(doc_id)
    get_vector_store().delete_by_doc_id(doc_id)
    from src.ingestion.tabular_ingest import cleanup_spreadsheet_tables
    await cleanup_spreadsheet_tables(doc_id, store, get_schema_registry())
    # Do not return success while a background cleanup may still fail silently.
    # The next insertion also reconciles stale IDs if this request is interrupted.
    try:
        from src.knowledge.graph_rag import reconcile_lightrag_with_metadata
        remaining = await store.list_documents()
        await reconcile_lightrag_with_metadata({d.doc_id for d in remaining})
    except Exception as error:
        logging.getLogger(__name__).exception("Graph cleanup after deleting %s failed", doc_id)
        raise HTTPException(status_code=503, detail=(
            "The document was removed from search, but knowledge graph cleanup failed. "
            "Retry deletion or use Rebuild from uploaded documents after correcting the model connection."
        )) from error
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


def _format_classify_detail(output: dict) -> str:
    """Drill-down HTML for the completed Classify Query step: query type +
    reason, sub-tasks, and the strategy-memory decision."""
    import html as _h
    qt = output.get("query_type", "")
    detail = f"<strong>Type:</strong> {_h.escape(str(qt))}"
    reason = output.get("reason") or ""
    if reason:
        detail += f"<br><strong>Reason:</strong> {_h.escape(str(reason))}"
    subs = output.get("sub_tasks") or []
    if subs:
        detail += "<br><strong>Sub-tasks:</strong> " + _h.escape(", ".join(str(s) for s in subs[:5]))
    sm = output.get("strategy_memory") or {}
    if sm.get("overrode"):
        detail += (f"<br><strong>Strategy memory:</strong> override {_h.escape(str(sm.get('llm_pick')))} "
                   f"&rarr; {_h.escape(str(sm.get('memory_best')))} (n={sm.get('count')}, "
                   f"margin={sm.get('margin')})")
    elif sm and sm.get("reason") not in (None, "disabled"):
        detail += (f"<br><strong>Strategy memory:</strong> kept {_h.escape(str(sm.get('llm_pick')))} "
                   f"({_h.escape(str(sm.get('reason')))})")
    return detail


async def _run_playground_with_deadline(query_id, coroutine, timeout):
    """Give Playground the same overall ceiling as asynchronous API jobs."""
    try:
        await asyncio.wait_for(coroutine, timeout=timeout)
    except asyncio.TimeoutError:
        job = _playground_jobs.get(query_id)
        if job is not None:
            job.update(step="error", result_html="", active_substep="",
                       error=f"Query exceeded the {timeout}-second overall deadline while waiting for {job.get('step', 'processing')}. Retry or adjust the query/model limits.")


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
    allowed_doc_ids = None
    if app_id:
        docs = await store.list_documents(None if "ALL" in user_groups else user_groups)
        allowed_doc_ids = [d.doc_id for d in docs if d.dataset_id == app_id]

    _playground_jobs[query_id] = {"step": "classify", "result_html": "", "error": "", "step_detail": "", "completed_steps": [], "active_substep": ""}

    def _format_live_step(node_name, node_output, current_state):
        """Generate live step detail HTML for the polling UI."""
        import html as _h
        output = dict(node_output) if isinstance(node_output, dict) else {}

        if node_name == "classify":
            return _format_classify_detail(output)
        elif node_name == "retrieve":
            rc = output.get("retrieved_chunks", [])
            SYNTHETIC = {"map-reduce", "knowledge-graph", "metadata-context"}
            regular = [c for c in rc if hasattr(c, 'metadata') and c.metadata.doc_id not in SYNTHETIC]
            synthetic = [c for c in rc if hasattr(c, 'metadata') and c.metadata.doc_id in SYNTHETIC]

            # Group regular chunks by document
            from collections import OrderedDict
            docs = OrderedDict()
            for c in regular:
                fn = c.metadata.filename
                if fn not in docs:
                    docs[fn] = []
                docs[fn].append(c)

            detail = f"<strong>Chunks retrieved:</strong> {len(regular)} from {len(docs)} documents"

            # Each document as a collapsible section with its chunks
            for fn, chunks_list in docs.items():
                chunks_list.sort(key=lambda c: c.metadata.chunk_index)
                top_score = max(c.score for c in chunks_list) if chunks_list else 0
                tier = getattr(chunks_list[0].metadata, 'chunk_size_tier', '')
                tier_label = f" [{tier}]" if tier else ''
                header = f"{fn}{tier_label} — {len(chunks_list)} chunks, relevance: {top_score:.2f}"
                chunks_html = ""
                for c in chunks_list:
                    snippet = _h.escape(c.text)
                    page = f" (page {c.metadata.page})" if c.metadata.page else ""
                    chunks_html += f'<div style="margin:0.3rem 0; padding:0.4rem 0.6rem; background:#1e293b; border-radius:4px; font-size:0.8rem;"><strong>Chunk {c.metadata.chunk_index}{page}</strong> <span style="opacity:0.6;">score: {c.score:.3f}</span><pre style="white-space:pre-wrap; margin:0.2rem 0 0 0; color:#e2e8f0;">{snippet}</pre></div>'
                detail += f'<details style="margin-top:0.4rem;"><summary style="cursor:pointer; font-weight:600; font-size:0.9rem;">{_h.escape(header)}</summary>{chunks_html}</details>'

            # Show map-reduce synthesis if present
            mr_chunks = [c for c in synthetic if c.metadata.doc_id == "map-reduce"]
            if mr_chunks:
                mr_text = mr_chunks[0].text
                detail += f'<br><details open><summary style="cursor:pointer; font-weight:600;">Map-Reduce Extraction ({len(mr_text):,} chars)</summary><pre style="font-size:0.8rem; white-space:pre-wrap; max-height:500px; overflow-y:auto; background:#1e293b; color:#e2e8f0; padding:0.5rem; border-radius:4px;">{_h.escape(mr_text)}</pre></details>'
            return detail
        elif node_name == "enrich":
            rc = output.get("retrieved_chunks", [])
            kg = [c for c in rc if hasattr(c, 'metadata') and c.metadata.filename == 'knowledge_graph']
            if kg:
                kg_text = kg[0].text
                return f'<details open><summary style="cursor:pointer; font-weight:600;">Knowledge Graph Context ({len(kg_text):,} chars)</summary><pre style="font-size:0.8rem; white-space:pre-wrap; max-height:500px; overflow-y:auto; background:#1e293b; color:#e2e8f0; padding:0.5rem; border-radius:4px;">{_h.escape(kg_text)}</pre></details>'
            return "<em>No graph enrichment</em>"
        elif node_name == "synthesize":
            return "<strong>Generating answer...</strong>"
        return ""

    inbound_headers = request.headers
    from src.generation.llm_client import resolve_llm_identity
    _llm_sid, _llm_aid = resolve_llm_identity(headers=inbound_headers, agent_id=play_user)
    _playground_jobs[query_id]["llm_session_id"] = _llm_sid
    _playground_jobs[query_id]["llm_agent_id"] = _llm_aid

    async def run_query():
        from src.generation.llm_client import llm_session
        from src.audit.activity import query_activity_span
        span_cm = query_activity_span(
            source="playground", tool="playground",
            username=play_user, user_groups=user_groups,
            query_text=question,
        )
        span = await span_cm.__aenter__()
        _session_cm = llm_session(session_id=_llm_sid, agent_id=_llm_aid)
        _session_cm.__enter__()
        try:
            import time, html as html_mod
            import asyncio as _asyncio

            # Check query cache first (unless skip_cache is set) — shared decision
            # (same embed -> lookup -> judge path the public query API uses).
            from src.agent.profiles import active_snapshot
            answer_profile = active_snapshot()
            _skip_cache = skip_cache == "true"
            _playground_jobs[query_id]["step"] = "cache_check"
            from src.retrieval.query_cache import judged_cache_lookup, cache_store
            _decision = await judged_cache_lookup(question, user_groups, skip_cache=_skip_cache, metadata_store=store, dataset_id=app_id, allowed_doc_ids=allowed_doc_ids, mode=mode, answer_profile=answer_profile)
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
                    age_str = f"{int(cached_age)}s ago"
                elif cached_age < 86400:
                    age_str = f"{int(cached_age/3600)}h ago"
                else:
                    age_str = f"{int(cached_age/86400)}d ago"

                confidence_pct = int(judgment.get("confidence", 0) * 100)
                judge_reason = html_mod.escape(judgment.get("reason", ""))

                citations = cached.get("citations", [])
                citations_html = "".join(_citation_html(c, i) for i, c in enumerate(citations, 1))
                from src.figures.service import answer_images, preview_html
                from src.figures.presentation import inline_images
                images = await answer_images(question, citations, user_groups, store, answer_profile)
                citations_html += preview_html(images)
                illustrated = inline_images(cached['answer'], images, url_field="content_url")

                result_html = f"""<div class="trace-panel">
                <div class="trace-header">
                    <span style="color:#16a34a; font-weight:600;">&#9889; Cache Hit</span>
                    <span>Original query: <strong>{html_mod.escape(cached.get('cached_query', ''))}</strong></span>
                    <span>Cached: <strong>{age_str}</strong></span>
                    <span>Lookup: <strong>{cache_time}s</strong></span>
                </div>
                <div class="trace-step-wrap">
                    <div class="trace-step" style="background:#16a34a; color:white;">
                        <span>&#9889; Step 1 of 5: Check Cache — <strong>HIT</strong> (similarity ≥ 92%)</span>
                        <span class="trace-time">{cache_time}s</span>
                    </div>
                    <div class="trace-detail expanded" style="padding:0.5rem 1rem; font-size:0.85rem; background:#f0fdf4; border-left:3px solid #16a34a;">
                        <strong>LLM Judge:</strong> Applicable ({confidence_pct}% confidence)<br>
                        <strong>Reason:</strong> {judge_reason}<br>
                        <strong>Judge time:</strong> {judge_time}s
                    </div>
                </div>
                <div class="trace-step-wrap">
                    <div class="trace-step" style="opacity:0.4;">
                        <span>&#9898; Step 2 of 5: Classify Query — skipped</span>
                    </div>
                </div>
                <div class="trace-step-wrap">
                    <div class="trace-step" style="opacity:0.4;">
                        <span>&#9898; Step 3 of 5: Retrieve Documents — skipped</span>
                    </div>
                </div>
                <div class="trace-step-wrap">
                    <div class="trace-step" style="opacity:0.4;">
                        <span>&#9898; Step 4 of 5: Knowledge Graph Enrichment — skipped</span>
                    </div>
                </div>
                <div class="trace-step-wrap">
                    <div class="trace-step" style="opacity:0.4;">
                        <span>&#9898; Step 5 of 5: Generate Answer — skipped</span>
                    </div>
                </div>
                </div>
                <div class="result-card">
                    <div class="result-meta">Groups: {escape_html(', '.join(user_groups))} | Source: Cache</div>
                    <div class="result-answer">{escape_html(render_citations(illustrated, citations, local_links=True))}</div>
                    <h3 style="margin-bottom:0.5rem; font-size:0.95rem;">Citations ({len(citations)})</h3>
                    {citations_html or '<p>No citations.</p>'}
                </div>"""

                _playground_jobs[query_id] = {"step": "complete", "result_html": result_html, "error": ""}
                span.cache_hit = True
                span.strategy = "cache"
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
                scope = await resolve_query_scope(user_groups, store, dataset_id=app_id,
                    allowed_doc_ids=allowed_doc_ids, mode=mode, answer_profile=answer_profile, question=question)
                clarification = edition_clarification({'answer_profile':answer_profile,
                    'revision_missing_details':scope.missing_details, 'warnings':scope.warnings})
                if clarification:
                    result = {'context':clarification['answer']}
                else:
                    result = await query_graph(question, mode="hybrid", user_groups=user_groups,
                        dataset_id=app_id, allowed_doc_ids=list(scope.doc_ids))
                    if scope.warnings:
                        result['context'] = result.get('context','') + '\n\n' + '\n'.join(scope.warnings)
                elapsed = round(time.time() - start_time, 1)
                answer = result.get("context", "No graph data available.")

                result_html = f"""<div class="trace-panel">
                    <div class="trace-header">
                        <span>Mode: <strong>Knowledge Graph Only</strong></span>
                        <span>Total: <strong>{elapsed}s</strong></span>
                    </div>
                </div>
                <div class="result-card">
                    <div class="result-meta">Groups: {escape_html(', '.join(user_groups))} | Source: LightRAG</div>
                    <div class="result-answer">{html_mod.escape(render_citations(answer, citations, local_links=True))}</div>
                </div>"""
                _playground_jobs[query_id] = {"step": "complete", "result_html": result_html, "error": ""}
                return

            from src.agent.graph import create_agent_graph
            from src.agent.state import AgentState
            from langgraph.graph import END

            # Build graph WITHOUT synthesize — we'll stream that separately
            from src.agent.classifier import classify_query
            from src.agent.strategies.lookup import retrieve_lookup
            from src.agent.strategies.sweep import retrieve_sweep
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
                dataset_id=app_id or 0,
                **({"allowed_doc_ids": allowed_doc_ids} if allowed_doc_ids is not None else {}),
            )
            # Live classify sub-step reporter -> records onto the job dict, which
            # the status poll returns whole, so the UI can show what classify is doing.
            initial_state["progress"] = lambda name, detail=None: _record_substep(query_id, name)

            # Node execution order — retrieve and enrich run in parallel after classify.
            # merge is a no-op (instant), so we skip it in the UI and jump to synthesize.
            _STEP_ORDER = ["classify", "retrieve", "enrich", "merge", "synthesize"]

            steps_data = [{"step": "cache_check", "time": cache_time, "output": {"result": "miss"}}]
            _playground_jobs[query_id]["completed_steps"].append({"step": "cache_check", "time": cache_time, "detail": f"<strong>Result:</strong> miss ({cache_time}s)"})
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

                    # Skip the merge node in UI — it's a no-op
                    if node_name != "merge":
                        # Structured lookup is computed inside the retrieve node; emit it as
                        # its own step (displayed before Retrieve) when a trace is present.
                        if node_name == "retrieve" and output.get("structured_trace"):
                            st = output["structured_trace"]
                            try:
                                sl_detail = _format_structured_lookup(st)
                            except Exception:
                                sl_detail = "<em>(structured lookup render error)</em>"
                            steps_data.append({"step": "structured_lookup", "time": 0.0, "output": {"structured_trace": st}})
                            _playground_jobs[query_id]["completed_steps"].append(
                                {"step": "structured_lookup", "time": 0.0, "detail": sl_detail})
                        step_entry = {"step": node_name, "time": node_elapsed, "detail": _format_live_step(node_name, node_output, final_state)}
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
                        _playground_jobs[query_id]["step_detail"] = _format_live_step(node_name, node_output, final_state)

                    step_start = now
                    if isinstance(node_output, dict):
                        from src.agent.state import _merge_chunks
                        merged = _merge_chunks(final_state.get("retrieved_chunks", []), node_output.get("retrieved_chunks", []))
                        final_state.update(node_output)
                        final_state["retrieved_chunks"] = merged


            # Use the same synthesis and structured clarification contract as the
            # API and profile preview. Do not stream the model's JSON envelope.
            from src.agent.synthesizer import synthesize_answer
            _playground_jobs[query_id]["step"] = "synthesize"
            synth_start = time.time()
            _playground_jobs[query_id]["active_substep"] = f"Waiting for the model; each response has a {settings.vllm_request_timeout}-second total deadline."
            checked = await asyncio.to_thread(synthesize_answer, final_state)
            _playground_jobs[query_id]["active_substep"] = ""
            final_state.update(checked)
            answer = checked["answer"]
            synth_elapsed = round(time.time() - synth_start, 2)
            steps_data.append({"step": "synthesize", "time": synth_elapsed,
                               "output": {"answer": answer, "citations": final_state["citations"]}})
            _playground_jobs[query_id]["completed_steps"].append(
                {"step": "synthesize", "time": synth_elapsed,
                 "detail": f"<strong>Answer length:</strong> {len(answer)} chars<br><strong>Citations:</strong> {len(final_state['citations'])}"})

            total_time = sum(s["time"] for s in steps_data)
            chunks = final_state.get("retrieved_chunks", [])
            query_type = str(final_state.get("query_type", "lookup"))

            # Build trace with expandable step details
            step_labels = {"cache_check": "Check Cache", "classify": "Classify Query", "structured_lookup": "Structured Lookup", "retrieve": "Retrieve Documents", "enrich": "Knowledge Graph", "synthesize": "Generate Answer"}

            def format_step_detail(step_name, output):
                """Format step output for display."""
                if step_name == "cache_check":
                    result = output.get("result", "miss")
                    if result == "miss":
                        return "<strong>Cache:</strong> No match found — running full pipeline"
                    return f"<strong>Cache:</strong> {result}"
                elif step_name == "structured_lookup":
                    try:
                        return _format_structured_lookup(output.get("structured_trace", {}))
                    except Exception:
                        return "<em>(structured lookup render error)</em>"
                elif step_name == "classify":
                    qt = output.get("query_type", "")
                    subs = output.get("sub_tasks", [])
                    detail = f"<strong>Query Type:</strong> {qt}<br>"
                    if subs:
                        detail += "<strong>Sub-tasks:</strong><ul>" + "".join(f"<li>{s}</li>" for s in subs) + "</ul>"
                    sm = output.get("strategy_memory") or {}
                    if sm.get("overrode"):
                        detail += f"<br><strong>Strategy memory override:</strong> {sm.get('llm_pick')} &rarr; {sm.get('memory_best')} (n={sm.get('count')}, margin={sm.get('margin')})"
                    return detail
                elif step_name == "retrieve":
                    rc = output.get("retrieved_chunks", [])
                    SYNTHETIC = {"map-reduce", "knowledge-graph", "metadata-context"}
                    regular = [c for c in rc if hasattr(c, 'metadata') and c.metadata.doc_id not in SYNTHETIC]
                    synthetic = [c for c in rc if hasattr(c, 'metadata') and c.metadata.doc_id in SYNTHETIC]

                    from collections import OrderedDict
                    docs = OrderedDict()
                    for c in regular:
                        fn = c.metadata.filename
                        if fn not in docs:
                            docs[fn] = []
                        docs[fn].append(c)

                    detail = f"<strong>Chunks retrieved:</strong> {len(regular)} from {len(docs)} documents"

                    for fn, chunks_list in docs.items():
                        chunks_list.sort(key=lambda c: c.metadata.chunk_index)
                        top_score = max(c.score for c in chunks_list) if chunks_list else 0
                        tier = getattr(chunks_list[0].metadata, 'chunk_size_tier', '')
                        tier_label = f" [{tier}]" if tier else ''
                        header = f"{fn}{tier_label} — {len(chunks_list)} chunks, relevance: {top_score:.2f}"
                        chunks_html = ""
                        for c in chunks_list:
                            snippet = html_mod.escape(c.text)
                            page = f" (page {c.metadata.page})" if c.metadata.page else ""
                            chunks_html += f'<div style="margin:0.3rem 0; padding:0.4rem 0.6rem; background:#1e293b; border-radius:4px; font-size:0.8rem;"><strong>Chunk {c.metadata.chunk_index}{page}</strong> <span style="opacity:0.6;">score: {c.score:.3f}</span><pre style="white-space:pre-wrap; margin:0.2rem 0 0 0; color:#e2e8f0;">{snippet}</pre></div>'
                        detail += f'<details style="margin-top:0.4rem;"><summary style="cursor:pointer; font-weight:600; font-size:0.9rem;">{html_mod.escape(header)}</summary>{chunks_html}</details>'

                    mr_chunks = [c for c in synthetic if c.metadata.doc_id == "map-reduce"]
                    if mr_chunks:
                        mr_text = mr_chunks[0].text
                        detail += f'<br><details open><summary style="cursor:pointer; font-weight:600;">Map-Reduce Extraction ({len(mr_text):,} chars)</summary><pre style="font-size:0.8rem; white-space:pre-wrap; max-height:500px; overflow-y:auto; background:#1e293b; color:#e2e8f0; padding:0.5rem; border-radius:4px;">{html_mod.escape(mr_text)}</pre></details>'
                    return detail
                elif step_name == "enrich":
                    rc = output.get("retrieved_chunks", [])
                    kg_chunks = [c for c in rc if (c.metadata.filename if hasattr(c, 'metadata') else '') == 'knowledge_graph']
                    if kg_chunks:
                        text = kg_chunks[0].text if hasattr(kg_chunks[0], 'text') else ''
                        return f"<strong>Knowledge graph context added:</strong><pre style='font-size:0.8rem; white-space:pre-wrap;'>{html_mod.escape(text)}</pre>"
                    return "<em>No knowledge graph enrichment applied</em>"
                elif step_name == "evaluate":
                    needs = output.get("needs_reretrieval", False)
                    return f"<strong>Sufficient context:</strong> {'No — re-retrieving' if needs else 'Yes'}"
                elif step_name == "synthesize":
                    ans = output.get("answer", "")
                    cits = output.get("citations", [])
                    return f"<strong>Answer length:</strong> {len(ans)} chars<br><strong>Citations:</strong> {len(cits)}"
                return f"<pre style='font-size:0.75rem;'>{html_mod.escape(str(output)[:500])}</pre>"

            steps_html = ""
            for i, s in enumerate(steps_data):
                label = step_labels.get(s["step"], s["step"])
                detail = format_step_detail(s["step"], s["output"])
                step_id = f"step-detail-{query_id}-{i}"
                steps_html += f"""<div class="trace-step-wrap">
                    <div class="trace-step" onclick="document.getElementById('{step_id}').classList.toggle('expanded')" style="cursor:pointer;">
                        <span>&#9989; Step {i+1} of {len(steps_data)}: {label} &#9660;</span>
                        <span class="trace-time">{s['time']}s</span>
                    </div>
                    <div id="{step_id}" class="trace-detail">{detail}</div>
                </div>"""

            trace_html = f"""<div class="trace-panel">
                <div class="trace-header">
                    <span>Query Type: <strong>{query_type}</strong></span>
                    <span>Chunks: <strong>{len(chunks)}</strong></span>
                    <span>Total: <strong>{round(total_time, 1)}s</strong></span>
                </div>
                {steps_html}
            </div>"""

            # Citations: use the synthesizer's list (final_state["citations"]) as the
            # single source of truth — it already dedupes by doc, looks up source_url,
            # excludes synthetic chunks, AND adds structured/SQL source-document
            # citations. ANALYTICAL answers carry no chunks, so rebuilding from
            # `chunks` here (as this handler used to) dropped those SQL citations.
            citations = final_state.get("citations", [])

            citations_html = "".join(_citation_html(c.model_dump(), i) for i, c in enumerate(citations, 1))
            from src.figures.service import answer_images, preview_html
            from src.figures.presentation import inline_images
            images = await answer_images(question, citations, user_groups, store, answer_profile)
            citations_html += preview_html(images)
            illustrated = inline_images(answer, images, url_field="content_url")

            evidence_warnings = "".join(f'<p class="status-err">{html_mod.escape(w)}</p>' for w in final_state.get("warnings", []))
            result_html = f"""{trace_html}{evidence_warnings}
            <div class="result-card">
                <div class="result-meta">Groups: {escape_html(', '.join(user_groups))}</div>
                <div class="result-answer">{html_mod.escape(render_citations(illustrated, citations, local_links=True))}</div>
                <h3 style="margin-bottom:0.5rem; font-size:0.95rem;">Citations ({len(citations)})</h3>
                {citations_html or '<p>No citations.</p>'}
            </div>"""

            _playground_jobs[query_id] = {"step": "complete", "result_html": result_html, "error": ""}
            span.strategy = query_type or ""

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

                # Check map-reduce results for MAP precision
                mr_chunks = [c for c in chunks if c.metadata.doc_id == "map-reduce"]
                if mr_chunks:
                    mr_text = mr_chunks[0].text
                    # Count "[filename]:" entries in map-reduce output
                    import re
                    mr_entries = re.findall(r'\[([^\]]+\.(?:md|pdf|docx))\]:', mr_text)
                    metrics.docs_relevant = len(set(mr_entries))
                    metrics.docs_map_read = metrics.docs_discovered  # approximate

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

                # Build filename→doc_id map
                fn_to_docid = {}
                doc_fn_map = {}
                for c in chunks:
                    if c.metadata.doc_id not in SYNTHETIC_IDS:
                        fn_to_docid[c.metadata.filename] = c.metadata.doc_id
                        doc_fn_map[c.metadata.doc_id] = c.metadata.filename

                # Parse map-reduce to find relevant vs irrelevant docs
                mr_relevant_ids = []
                mr_irrelevant_ids = []
                mr_chunks = [c for c in chunks if c.metadata.doc_id == "map-reduce"]
                if mr_chunks:
                    import re as _re
                    mr_text = mr_chunks[0].text
                    mr_filenames = set(_re.findall(r'\[([^\]]+\.(?:md|pdf|docx))\]:', mr_text))
                    mr_relevant_ids = [fn_to_docid[fn] for fn in mr_filenames if fn in fn_to_docid]
                    # Discovered docs NOT in MAP-relevant results = irrelevant
                    # (Don't include cited_ids — citations come from sweep raw chunks too)
                    relevant_set = set(mr_relevant_ids)
                    mr_irrelevant_ids = [did for did in doc_fn_map if did not in relevant_set]
                    import logging as _fb_log
                    _fb_log.getLogger(__name__).info(
                        f"Feedback: {len(mr_relevant_ids)} relevant, {len(mr_irrelevant_ids)} irrelevant, {len(cited_ids)} cited"
                    )

                # Don't log irrelevant docs as cited — they appear in citations
                # from sweep raw chunks but MAP determined they're irrelevant
                irrelevant_set = set(mr_irrelevant_ids)
                clean_cited_ids = [did for did in cited_ids if did not in irrelevant_set]

                await log_feedback(
                    query_text=question,
                    query_vector=query_vector,
                    query_type=query_type,
                    user_groups=user_groups,
                    cited_doc_ids=clean_cited_ids,
                    relevant_doc_ids=mr_relevant_ids,
                    irrelevant_doc_ids=mr_irrelevant_ids,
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
                    docs_relevant=len(mr_relevant_ids) if mr_relevant_ids else 0,
                    docs_cited=len(citations),
                    answer_length=len(answer),
                    total_time_seconds=round(total_time, 2),
                )
            except Exception:
                pass

        except Exception as e:
            import traceback
            _playground_jobs[query_id] = {"step": "error", "result_html": "", "error": f"{e}\n{traceback.format_exc()}"}
            span.status = "error"
            span.error = str(e)[:200]
        finally:
            _session_cm.__exit__(None, None, None)
            await span_cm.__aexit__(None, None, None)

    asyncio.create_task(_run_playground_with_deadline(query_id, run_query(), settings.async_query_timeout_seconds))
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
            result, trace = await run_agent_with_trace(
                question=question,
                user_groups=user_groups,
                vector_store=get_vector_store(),
                schema_registry=get_schema_registry(),
                metadata_store=get_metadata_store(),
            )
            span.strategy = trace.query_type or result.query_type or ""

            # Build trace timeline
            step_labels = {
                "classify": "Classify Query",
                "retrieve": "Retrieve Documents",
                "enrich": "Knowledge Graph",
                "synthesize": "Generate Answer",
            }
            steps_html = ""
            for s in trace.steps:
                label = step_labels.get(s["step"], s["step"])
                status_icon = "&#9989;" if s["status"] == "done" else "&#x1F504;"
                steps_html += f'<div class="trace-step"><span>{status_icon} {label}</span><span class="trace-time">{s["time"]}s</span></div>'

            trace_html = f"""
            <div class="trace-panel">
                <div class="trace-header">
                    <span>Query Type: <strong>{trace.query_type or 'lookup'}</strong></span>
                    <span>Chunks: <strong>{trace.chunks_retrieved}</strong></span>
                    <span>Total: <strong>{trace.total_time}s</strong></span>
                </div>
                <div class="trace-steps">{steps_html}</div>
            </div>"""

            citations_html = "".join(_citation_html(c.model_dump(), i) for i, c in enumerate(result.citations, 1))
            from src.figures.service import answer_images, preview_html
            from src.figures.presentation import inline_images
            images = await answer_images(question, result.citations, user_groups, store)
            citations_html += preview_html(images)
            illustrated = inline_images(result.answer, images, url_field="content_url")

            return HTMLResponse(f"""
            {trace_html}
            <div class="result-card">
                <div class="result-meta">Groups: {escape_html(', '.join(user_groups))}</div>
                <div class="result-answer">{escape_html(render_citations(illustrated, result.citations, local_links=True))}</div>
                <h3 style="margin-bottom:0.5rem; font-size:0.95rem;">Citations ({len(result.citations)})</h3>
                {citations_html or '<p>No citations.</p>'}
            </div>""")
        except Exception as e:
            span.status = "error"
            span.error = str(e)[:200]
            import traceback
            return HTMLResponse(f'<div class="status-err">Error: {e}<br><pre style="font-size:0.75rem;">{traceback.format_exc()}</pre></div>')


@router.post("/api/documents/upload")
async def bulk_upload(
    files: List[UploadFile] = File(...),
    acl_groups: str = Form(""),
    category: str = Form(""),
    dataset_id: int = Form(0),
    auto_categorize: str = Form(""),
    build_graph: str = Form(""),
):
    groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
    do_auto_cat = auto_categorize == "true"
    do_build_graph = build_graph == "true"

    # Inherit defaults from dataset if selected
    if dataset_id > 0:
        store = get_metadata_store()
        app = await store.get_dataset(dataset_id)
        if app:
            if not groups and app.default_acl_groups:
                groups = app.default_acl_groups

    # Start the queue worker if not running
    await ingest_queue.start_worker(get_vector_store(), get_metadata_store())

    job_ids = []
    for file in files:
        tmp_path = await save_upload(file)

        job_id = ingest_queue.enqueue(
            filename=file.filename, file_path=str(tmp_path),
            acl_groups=groups, uploaded_by="admin",
            category=category, dataset_id=dataset_id,
            auto_categorize=do_auto_cat, build_graph=do_build_graph,
        )
        job_ids.append((file.filename, job_id))

    results = "".join(
        f'<div class="upload-result upload-ok">{fname} — queued (job {jid})</div>'
        for fname, jid in job_ids
    )
    results += '<div style="margin-top:0.5rem;"><a href="/admin/queue">View Queue Status</a></div>'
    return HTMLResponse(results)


@router.get("/queue", response_class=HTMLResponse)
async def queue_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    jobs = ingest_queue.list_jobs()
    return templates.TemplateResponse(request, "queue.html", {"jobs": jobs})


@router.get("/api/queue/status")
async def queue_status():
    import time as _time

    # Clean up completed crawls older than 5 minutes
    stale = [cid for cid, c in _active_crawls.items()
             if c["status"] == "complete" and _time.time() - c["started_at"] > 300]
    for cid in stale:
        del _active_crawls[cid]

    # Active crawls section
    crawl_html = ""
    for cid, crawl in _active_crawls.items():
        elapsed = int(_time.time() - crawl["started_at"])
        if crawl["status"] == "crawling":
            status = '<span style="color:#2563eb; font-weight:600;">Crawling</span>'
            current = f' — {crawl.get("current_url", "")}'
        elif crawl["status"] == "complete":
            status = '<span class="status-ok">Complete</span>'
            current = ""
        else:
            status = crawl["status"]
            current = ""
        crawl_html += f"""<tr>
            <td><strong>{crawl['name']}</strong></td>
            <td>{status}</td>
            <td>{crawl['pages_found']} found / {crawl['pages_ingested']} ingested</td>
            <td>{elapsed}s</td>
        </tr>"""

    if crawl_html:
        crawl_html = f"""<h3 style="margin-bottom:0.5rem;">Active Crawls</h3>
        <table style="margin-bottom:1.5rem;">
            <thead><tr><th>Connector</th><th>Status</th><th>Progress</th><th>Time</th></tr></thead>
            <tbody>{crawl_html}</tbody>
        </table>"""

    jobs = ingest_queue.list_jobs()
    if not jobs and not crawl_html:
        return HTMLResponse('<p>No ingestion jobs.</p>')
    if not jobs:
        return HTMLResponse(crawl_html + '<p>No ingestion jobs.</p>')

    rows = ""
    for job in jobs:
        if job.step == "complete":
            status = '<span class="status-ok">Complete</span>'
        elif job.step == "failed":
            status = '<span class="status-err">Failed</span>'
        elif job.step == "queued":
            status = "Queued"
        else:
            status = f'<span style="color: #2563eb; font-weight: 600;">{job.step}</span>'

        elapsed = ""
        if job.completed_at > 0:
            elapsed = f"{job.completed_at - job.created_at:.1f}s"
        elif job.step != "queued":
            import time
            elapsed = f"{time.time() - job.created_at:.0f}s..."

        error_row = ""
        if job.step == "failed":
            error_row = f'<tr><td colspan="7" class="status-err" style="font-size:0.85rem;">{job.error}</td></tr>'

        if job.step == 'complete':
            kg_info = f"{job.entity_count} / {job.relationship_count}"
        elif job.step == 'extracting_entities':
            kg_info = f'<span style="color: #2563eb;">{job.entity_count} / {job.relationship_count}...</span>'
        else:
            kg_info = '-'

        rows += f"""<tr>
            <td>{job.filename}</td><td>{status}</td><td>{job.progress}</td>
            <td>{job.uploaded_by}</td><td>{job.category or '-'}</td>
            <td>{job.chunk_count if job.chunk_count > 0 else '-'}</td>
            <td>{kg_info}</td>
            <td>{elapsed}</td>
        </tr>{error_row}"""

    return HTMLResponse(crawl_html + f"""<table>
        <thead><tr><th>File</th><th>Status</th><th>Progress</th><th>Uploaded By</th><th>Category</th><th>Chunks</th><th>Entities / Rels</th><th>Time</th></tr></thead>
        <tbody>{rows}</tbody>
    </table>""")


@router.get("/knowledge-graph", response_class=HTMLResponse)
async def knowledge_graph_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    # Load full graph for initial render (admin view) — prefer live in-memory graph
    store = get_metadata_store()
    from src.knowledge.graph_rag import load_graph_for_ui
    entities, relationships = await load_graph_for_ui()
    apps = await store.list_datasets()
    personas = await store.list_personas(active_only=True)
    return templates.TemplateResponse(request, "knowledge_graph.html", {
        "entities": entities, "relationships": relationships, "datasets": apps,
        "personas": personas,
    })


@router.post("/api/knowledge-graph/rebuild")
async def rebuild_knowledge_graph():
    """Queue graph-only recovery for the current catalog; source/index data are retained."""
    if ingest_queue.has_active_jobs():
        raise HTTPException(status_code=409, detail="Wait for current ingestion or graph rebuild jobs to finish")
    docs = await get_metadata_store().list_documents()
    # Recheck after the database await so simultaneous requests cannot enqueue
    # two batches. Enqueue itself is synchronous and deduplicates active doc IDs.
    if ingest_queue.has_active_jobs():
        raise HTTPException(status_code=409, detail="Ingestion or a graph rebuild has just started")
    await ingest_queue.start_worker(get_vector_store(), get_metadata_store())
    job_ids = [ingest_queue.enqueue_graph_rebuild(doc) for doc in docs]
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


def _load_lightrag_graph():
    """Load LightRAG graph data from GraphML file (runs in thread)."""
    import re as re_mod
    from pathlib import Path

    entities = []
    relationships = []
    junk = {"entity_name", "source_entity", "target_entity", "entity_type"}

    try:
        graphml = Path("data/lightrag/graph_chunk_entity_relation.graphml")
        if not graphml.exists():
            return entities, relationships

        content = graphml.read_text()

        # Parse nodes: <node id="NAME">...<data key="d1">TYPE</data>...</node>
        for match in re_mod.finditer(
            r'<node id="([^"]+)"[^>]*>.*?<data key="d1">(.*?)</data>',
            content, re_mod.DOTALL
        ):
            name = match.group(1)
            etype = match.group(2).strip()
            if name.lower() not in junk and etype not in ("UNKNOWN", "entity_type"):
                entities.append({"name": name, "type": etype})

        # Parse edges: <edge source="SRC" target="TGT">...<data key="d8">DESC</data>...</edge>
        for match in re_mod.finditer(
            r'<edge source="([^"]+)" target="([^"]+)"[^>]*>(.*?)</edge>',
            content, re_mod.DOTALL
        ):
            src = match.group(1)
            tgt = match.group(2)
            desc_match = re_mod.search(r'<data key="d8">(.*?)</data>', match.group(3), re_mod.DOTALL)
            desc = ""
            if desc_match:
                desc = desc_match.group(1).split("&lt;SEP&gt;")[0].split("<SEP>")[0].strip()[:120]
            if src.lower() not in junk and tgt.lower() not in junk:
                relationships.append({"source": src, "target": tgt, "label": desc})
    except Exception:
        pass
    return entities, relationships


@router.post("/api/knowledge-graph/merge/{proposal_id}/approve")
async def approve_merge(proposal_id: int):
    store = get_metadata_store()
    await store.approve_merge(proposal_id)
    return HTMLResponse('<td colspan="5" class="status-ok">Merged</td>')


@router.post("/api/knowledge-graph/merge/{proposal_id}/reject")
async def reject_merge(proposal_id: int):
    store = get_metadata_store()
    await store.reject_merge(proposal_id)
    return HTMLResponse('<td colspan="5">Rejected</td>')


@router.get("/api/knowledge-graph/graph-data")
async def knowledge_graph_data(query: str = "", entity_type: str = "", entity_id: int = 0):
    """Return graph data in Cytoscape.js format."""
    from fastapi.responses import JSONResponse
    store = get_metadata_store()

    TYPE_COLORS = {
        "person": "#2563eb", "organization": "#16a34a", "policy": "#dc2626",
        "project": "#ea580c", "system": "#9333ea", "date": "#6b7280",
        "location": "#0891b2", "document_section": "#ca8a04", "unknown": "#9ca3af",
    }

    nodes = {}
    edges = []

    if entity_id:
        # Show focused entity + its neighbors
        details = await store.get_entity_details(entity_id)
        if details["entity"]:
            ent = details["entity"]
            nodes[ent["id"]] = {"name": ent["name"], "type": ent["type"], "mentions": len(details["mentions"])}
            for r in details["relationships"]:
                # Add related entity as node
                related_entities = await store.search_entities(r["related_entity"], entity_type=r["entity_type"] or None)
                if related_entities:
                    rel_ent = related_entities[0]
                    rel_details = await store.get_entity_details(rel_ent.id)
                    nodes[rel_ent.id] = {"name": rel_ent.name, "type": rel_ent.entity_type, "mentions": len(rel_details["mentions"])}
                    if r["direction"] == "outgoing":
                        edges.append({"source": ent["id"], "target": rel_ent.id, "label": r["relationship_type"]})
                    else:
                        edges.append({"source": rel_ent.id, "target": ent["id"], "label": r["relationship_type"]})
    elif query:
        entities = await store.search_entities(query, entity_type=entity_type or None)
        for ent in entities[:20]:
            details = await store.get_entity_details(ent.id)
            nodes[ent.id] = {"name": ent.name, "type": ent.entity_type, "mentions": len(details["mentions"])}
            for r in details["relationships"]:
                related = await store.search_entities(r["related_entity"], entity_type=r["entity_type"] or None)
                if related:
                    rel = related[0]
                    rel_d = await store.get_entity_details(rel.id)
                    nodes[rel.id] = {"name": rel.name, "type": rel.entity_type, "mentions": len(rel_d["mentions"])}
                    if r["direction"] == "outgoing":
                        edges.append({"source": ent.id, "target": rel.id, "label": r["relationship_type"]})
                    else:
                        edges.append({"source": rel.id, "target": ent.id, "label": r["relationship_type"]})
    else:
        # Show all entities
        entities = await store.list_entities(entity_type=entity_type or None, limit=100)
        for ent in entities:
            details = await store.get_entity_details(ent.id)
            nodes[ent.id] = {"name": ent.name, "type": ent.entity_type, "mentions": len(details["mentions"])}
            for r in details["relationships"]:
                related = await store.search_entities(r["related_entity"], entity_type=r["entity_type"] or None)
                if related:
                    rel = related[0]
                    nodes[rel.id] = {"name": rel.name, "type": rel.entity_type, "mentions": 0}
                    if r["direction"] == "outgoing":
                        edges.append({"source": ent.id, "target": rel.id, "label": r["relationship_type"]})
                    else:
                        edges.append({"source": rel.id, "target": ent.id, "label": r["relationship_type"]})

    # Build Cytoscape elements
    elements = []
    for nid, data in nodes.items():
        size = max(20, min(60, 20 + data["mentions"] * 5))
        elements.append({
            "data": {
                "id": str(nid), "entityId": nid, "label": data["name"],
                "color": TYPE_COLORS.get(data["type"], "#9ca3af"), "size": size,
            }
        })

    seen_edges = set()
    for e in edges:
        key = (e["source"], e["target"], e["label"])
        if key not in seen_edges:
            seen_edges.add(key)
            elements.append({
                "data": {"source": str(e["source"]), "target": str(e["target"]), "label": e["label"]}
            })

    return JSONResponse({"elements": elements})


@router.get("/api/knowledge-graph/detail-json")
async def knowledge_graph_detail_json(entity_id: int = 0):
    from fastapi.responses import JSONResponse
    store = get_metadata_store()
    details = await store.get_entity_details(entity_id)
    return JSONResponse(details)


@router.post("/api/knowledge-graph/search")
async def search_knowledge_graph_api(query: str = Form(""), entity_type: str = Form("")):
    store = get_metadata_store()
    entities = await store.search_entities(query, entity_type=entity_type or None)
    rows = ""
    for e in entities:
        rows += f'<tr><td>{e.name}</td><td>{e.entity_type}</td><td>{e.first_seen_doc_id}</td><td><button hx-post="/admin/api/knowledge-graph/details" hx-vals=\'{{"entity_id": "{e.id}"}}\' hx-target="#kg-results" hx-swap="innerHTML">View</button></td></tr>'
    if not rows:
        return HTMLResponse(f'<p>No entities found matching "{query}".</p>')
    return HTMLResponse(f'<table><thead><tr><th>Name</th><th>Type</th><th>First Seen In</th><th>Actions</th></tr></thead><tbody>{rows}</tbody></table>')


@router.post("/api/knowledge-graph/details")
async def knowledge_graph_details(entity_id: int = Form(0)):
    store = get_metadata_store()
    details = await store.get_entity_details(entity_id)
    if not details["entity"]:
        return HTMLResponse("<p>Entity not found.</p>")
    entity = details["entity"]
    html = f'<div class="result-card"><h2>{entity["name"]} <span class="result-meta">({entity["type"]})</span></h2>'
    html += f'<h3>Mentioned in ({len(details["mentions"])} occurrences)</h3>'
    if details["mentions"]:
        html += '<table><thead><tr><th>Document</th><th>Chunk</th><th>Context</th></tr></thead><tbody>'
        for m in details["mentions"]:
            html += f'<tr><td>{m["doc_id"][:12]}...</td><td>{m["chunk_index"]}</td><td>{m["context_snippet"][:100]}</td></tr>'
        html += '</tbody></table>'
    html += f'<h3>Relationships ({len(details["relationships"])})</h3>'
    if details["relationships"]:
        html += '<table><thead><tr><th>Related Entity</th><th>Type</th><th>Relationship</th><th>Direction</th><th>Source Doc</th></tr></thead><tbody>'
        for r in details["relationships"]:
            html += f'<tr><td>{r["related_entity"]}</td><td>{r["entity_type"]}</td><td>{r["relationship_type"]}</td><td>{r["direction"]}</td><td>{r["doc_id"][:12]}...</td></tr>'
        html += '</tbody></table>'
    else:
        html += '<p>No relationships found.</p>'
    html += '<br><button onclick="window.location.href=\'/admin/knowledge-graph\'">Back to list</button></div>'
    return HTMLResponse(html)


# ---- Access control (ACL groups + playground personas) ----

def _escape_html(s: str) -> str:
    import html as _html
    return _html.escape(str(s or ""), quote=True)


def _acl_group_row_html(group, usage: dict | None = None) -> str:
    usage = usage or {}
    count = usage.get(group.name, 0)
    active_badge = "Yes" if group.active else "No"
    name = _escape_html(group.name)
    display = _escape_html(group.display_name or group.name)
    desc = _escape_html(group.description or "")
    toggle_label = "Deactivate" if group.active else "Activate"
    toggle_val = "false" if group.active else "true"
    row_class = "" if group.active else ' class="inactive-row"'
    return f"""<tr id="acl-row-{name}"{row_class}>
        <td><code>{name}</code></td>
        <td>{display}</td>
        <td>{desc}</td>
        <td>{count}</td>
        <td>{active_badge}</td>
        <td>
            <button class="small" hx-get="/admin/api/acl-groups/{name}/edit" hx-target="#acl-row-{name}" hx-swap="outerHTML">Edit</button>
            <button class="small secondary" hx-post="/admin/api/acl-groups/{name}/active" hx-vals='{{"active": "{toggle_val}"}}' hx-target="#acl-row-{name}" hx-swap="outerHTML">{toggle_label}</button>
        </td>
    </tr>"""


def _persona_row_html(persona, all_group_names: list[str] | None = None) -> str:
    del all_group_names  # reserved for edit form
    name = _escape_html(persona.name)
    display = _escape_html(persona.display_name or persona.name)
    role = _escape_html(persona.role or "")
    groups = _escape_html(", ".join(persona.groups or []))
    active_badge = "Yes" if persona.active else "No"
    toggle_label = "Deactivate" if persona.active else "Activate"
    toggle_val = "false" if persona.active else "true"
    row_class = "" if persona.active else ' class="inactive-row"'
    return f"""<tr id="persona-row-{name}"{row_class}>
        <td>{display}</td>
        <td><code>{name}</code></td>
        <td>{role}</td>
        <td>{groups}</td>
        <td>{active_badge}</td>
        <td>
            <button class="small" hx-get="/admin/api/personas/{name}/edit" hx-target="#persona-row-{name}" hx-swap="outerHTML">Edit</button>
            <button class="small secondary" hx-post="/admin/api/personas/{name}/active" hx-vals='{{"active": "{toggle_val}"}}' hx-target="#persona-row-{name}" hx-swap="outerHTML">{toggle_label}</button>
            <button class="small danger" hx-delete="/admin/api/personas/{name}" hx-confirm="Delete persona '{name}'?" hx-target="#persona-row-{name}" hx-swap="outerHTML">Delete</button>
        </td>
    </tr>"""


def _group_checkboxes_html(selected: list[str], all_names: list[str], field_name: str = "groups") -> str:
    selected_set = set(selected or [])
    if not all_names:
        return '<span class="section-desc">No ACL groups registered yet.</span>'
    boxes = []
    for g in all_names:
        checked = " checked" if g in selected_set else ""
        boxes.append(
            f'<label class="checkbox-chip"><input type="checkbox" name="{field_name}" value="{_escape_html(g)}"{checked}> {_escape_html(g)}</label>'
        )
    return f'<div class="checkbox-grid">{"".join(boxes)}</div>'


@router.post("/api/acl-groups/add")
async def acl_group_add(
    name: str = Form(""),
    display_name: str = Form(""),
    description: str = Form(""),
):
    store = get_metadata_store()
    name = name.strip()
    if not name:
        return HTMLResponse('<span class="status-err">Group name is required.</span>')
    existing = await store.get_acl_group(name)
    if existing:
        return HTMLResponse(f'<span class="status-err">Group "{_escape_html(name)}" already exists.</span>')
    group = await store.add_acl_group(
        name=name,
        display_name=display_name.strip() or name,
        description=description.strip(),
    )
    usage = await store.document_acl_group_usage()
    row = _acl_group_row_html(group, usage)
    return HTMLResponse(
        f'<span class="status-ok">Group "{_escape_html(name)}" created.</span>'
        f'<script>document.getElementById("acl-groups-body")?.insertAdjacentHTML("beforeend", {_json_attr(row)});</script>'
    )


def _json_attr(s: str) -> str:
    return json.dumps(s)


@router.get("/api/acl-groups/{name}/edit")
async def acl_group_edit_form(name: str):
    store = get_metadata_store()
    group = await store.get_acl_group(name)
    if not group:
        return HTMLResponse("<tr><td colspan='6'>Group not found</td></tr>")
    n = _escape_html(group.name)
    return HTMLResponse(f"""<tr id="acl-row-{n}">
        <form hx-post="/admin/api/acl-groups/{n}/update" hx-target="#acl-row-{n}" hx-swap="outerHTML">
        <td><code>{n}</code></td>
        <td><input type="text" name="display_name" value="{_escape_html(group.display_name)}" style="width:100%;"></td>
        <td><input type="text" name="description" value="{_escape_html(group.description)}" style="width:100%;"></td>
        <td>—</td>
        <td>{'Yes' if group.active else 'No'}</td>
        <td>
            <button type="submit" class="small">Save</button>
            <button type="button" class="small secondary" hx-get="/admin/api/acl-groups/{n}/row" hx-target="#acl-row-{n}" hx-swap="outerHTML">Cancel</button>
        </td>
        </form>
    </tr>""")


@router.get("/api/acl-groups/{name}/row")
async def acl_group_row(name: str):
    store = get_metadata_store()
    group = await store.get_acl_group(name)
    if not group:
        return HTMLResponse("")
    usage = await store.document_acl_group_usage()
    return HTMLResponse(_acl_group_row_html(group, usage))


@router.post("/api/acl-groups/{name}/update")
async def acl_group_update(
    name: str,
    display_name: str = Form(""),
    description: str = Form(""),
):
    store = get_metadata_store()
    group = await store.update_acl_group(
        name,
        display_name=display_name.strip(),
        description=description.strip(),
    )
    if not group:
        return HTMLResponse("<tr><td colspan='6'>Group not found</td></tr>")
    usage = await store.document_acl_group_usage()
    return HTMLResponse(_acl_group_row_html(group, usage))


@router.post("/api/acl-groups/{name}/active")
async def acl_group_set_active(name: str, active: str = Form("true")):
    store = get_metadata_store()
    is_active = str(active).strip().lower() in ("true", "1", "on", "yes")
    group = await store.set_acl_group_active(name, is_active)
    if not group:
        return HTMLResponse("<tr><td colspan='6'>Group not found</td></tr>")
    usage = await store.document_acl_group_usage()
    return HTMLResponse(_acl_group_row_html(group, usage))


@router.post("/api/acl-groups/discover")
async def acl_group_discover():
    """Register orphan group names found on documents."""
    store = get_metadata_store()
    orphans = await store.discover_orphan_acl_groups()
    if not orphans:
        return HTMLResponse('<span class="status-ok">No unregistered groups found on documents.</span>')
    added = []
    for name in orphans:
        g = await store.add_acl_group(
            name=name,
            display_name=name.replace("_", " ").title(),
            description="Discovered from document ACLs",
        )
        if g:
            added.append(name)
    usage = await store.document_acl_group_usage()
    groups = await store.list_acl_groups(active_only=False)
    rows = "".join(_acl_group_row_html(g, usage) for g in groups)
    msg = (
        f'<span class="status-ok">Registered {len(added)} group(s): '
        f'{", ".join(_escape_html(a) for a in added)}.</span>'
    )
    return HTMLResponse(
        msg + f'<tbody id="acl-groups-body" hx-swap-oob="true">{rows}</tbody>'
    )


# ---- API applications & keys (service credentials) ----

def _api_key_row_html(key) -> str:
    kid = key.id
    prefix = _escape_html(key.key_prefix or "")
    label = _escape_html(key.label or "")
    created = key.created_at.strftime("%Y-%m-%d") if key.created_at else ""
    last = key.last_used_at.strftime("%Y-%m-%d %H:%M") if key.last_used_at else "—"
    revoked = key.revoked_at is not None or not key.active
    status = "Revoked" if revoked else "Active"
    row_class = ' class="inactive-row"' if revoked else ""
    actions = ""
    if not revoked:
        actions = (
            f'<button class="small danger" hx-post="/admin/api/api-keys/{kid}/revoke" '
            f'hx-confirm="Revoke this key? Clients using it will fail immediately." '
            f'hx-target="#api-key-row-{kid}" hx-swap="outerHTML">Revoke</button>'
        )
    return f"""<tr id="api-key-row-{kid}"{row_class}>
        <td><code>{prefix}</code></td>
        <td>{label}</td>
        <td>{status}</td>
        <td>{created}</td>
        <td>{last}</td>
        <td>{actions}</td>
    </tr>"""


def _api_app_block_html(app, keys: list) -> str:
    aid = app.id
    name = _escape_html(app.name)
    display = _escape_html(app.display_name or app.name)
    desc = _escape_html(app.description or "")
    active = "Yes" if app.active else "No"
    row_class = "" if app.active else ' class="inactive-row"'
    toggle_label = "Deactivate" if app.active else "Activate"
    toggle_val = "false" if app.active else "true"
    key_rows = "".join(_api_key_row_html(k) for k in keys) or (
        '<tr><td colspan="6" class="section-desc">No keys yet.</td></tr>'
    )
    return f"""<div class="api-app-card" id="api-app-{aid}"{row_class}>
      <div class="api-app-head">
        <div>
          <strong>{display}</strong>
          <code style="margin-left:0.5rem;">{name}</code>
          <span class="section-desc" style="margin-left:0.5rem;">Active: {active}</span>
          <p class="section-desc" style="margin:0.25rem 0 0;">{desc}</p>
        </div>
        <div>
          <button class="small secondary" hx-post="/admin/api/api-apps/{aid}/active"
            hx-vals='{{"active": "{toggle_val}"}}' hx-target="#api-apps-panel" hx-swap="innerHTML">{toggle_label}</button>
          <button class="small danger" hx-delete="/admin/api/api-apps/{aid}"
            hx-confirm="Delete application '{name}' and all its keys?"
            hx-target="#api-apps-panel" hx-swap="innerHTML">Delete</button>
        </div>
      </div>
      <table>
        <thead>
          <tr><th>Prefix</th><th>Label</th><th>Status</th><th>Created</th><th>Last used</th><th></th></tr>
        </thead>
        <tbody id="api-keys-body-{aid}">{key_rows}</tbody>
      </table>
      <form hx-post="/admin/api/api-apps/{aid}/keys" hx-target="#api-key-create-status-{aid}" hx-swap="innerHTML"
            style="margin-top:0.75rem;display:flex;gap:0.5rem;align-items:flex-end;flex-wrap:wrap;">
        <div class="form-group" style="margin:0;">
          <label>Key label</label>
          <input type="text" name="label" placeholder="e.g. prod, staging">
        </div>
        <button type="submit">Generate key</button>
        <span id="api-key-create-status-{aid}"></span>
      </form>
    </div>"""


async def _api_apps_panel_html() -> str:
    store = get_metadata_store()
    apps = await store.list_api_applications(active_only=False)
    if not apps:
        return '<p class="section-desc">No applications yet. Create one below.</p>'
    blocks = []
    for app in apps:
        keys = await store.list_api_keys_for_app(app.id, include_revoked=True)
        blocks.append(_api_app_block_html(app, keys))
    return "\n".join(blocks)


@router.post("/api/api-apps/add")
async def api_app_add(
    name: str = Form(""),
    display_name: str = Form(""),
    description: str = Form(""),
):
    store = get_metadata_store()
    name = name.strip()
    if not name:
        return HTMLResponse('<span class="status-err">Application name is required.</span>')
    app = await store.add_api_application(
        name=name, display_name=display_name.strip(), description=description.strip()
    )
    if not app:
        return HTMLResponse(
            f'<span class="status-err">Application "{_escape_html(name)}" already exists '
            f'(or invalid name).</span>'
        )
    from src.auth.api_key import reload_api_key_cache
    await reload_api_key_cache(store)
    panel = await _api_apps_panel_html()
    return HTMLResponse(
        f'<span class="status-ok">Application "{_escape_html(app.name)}" created.</span>'
        f'<div id="api-apps-panel" hx-swap-oob="true">{panel}</div>'
    )


@router.post("/api/api-apps/{app_id}/active")
async def api_app_set_active(app_id: int, active: str = Form("true")):
    store = get_metadata_store()
    val = str(active).lower() in ("true", "1", "yes", "on")
    await store.update_api_application(app_id, active=val)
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
        return HTMLResponse('<span class="status-err">Application not found.</span>')
    from src.auth.api_key import generate_api_key, hash_api_key, key_prefix, reload_api_key_cache
    secret = generate_api_key()
    rec = await store.add_api_key_record(
        application_id=app_id,
        key_hash=hash_api_key(secret),
        key_prefix=key_prefix(secret),
        label=label.strip(),
    )
    await reload_api_key_cache(store)
    keys = await store.list_api_keys_for_app(app_id, include_revoked=True)
    rows = "".join(_api_key_row_html(k) for k in keys)
    # Full secret shown once; refresh key table via OOB
    return HTMLResponse(
        f'<div class="status-ok" style="display:block;margin:0.5rem 0;">'
        f'New key created — copy it now; it will not be shown again.<br>'
        f'<code style="user-select:all;word-break:break-all;">{_escape_html(secret)}</code></div>'
        f'<tbody id="api-keys-body-{app_id}" hx-swap-oob="innerHTML">{rows}</tbody>'
    )


@router.post("/api/api-keys/{key_id}/revoke")
async def api_key_revoke(key_id: int):
    store = get_metadata_store()
    rec = await store.revoke_api_key(key_id)
    from src.auth.api_key import reload_api_key_cache
    await reload_api_key_cache(store)
    if not rec:
        return HTMLResponse('<span class="status-err">Key not found.</span>')
    return HTMLResponse(_api_key_row_html(rec))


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
        return HTMLResponse('<span class="status-err">Persona username is required.</span>')
    if await store.get_persona(name.strip().lower().replace(" ", "_")):
        return HTMLResponse(f'<span class="status-err">Persona "{_escape_html(name)}" already exists.</span>')
    # Form may send groups as list or single string depending on count
    if isinstance(groups, str):
        groups = [groups] if groups else []
    extras = [g.strip() for g in extra_groups.split(",") if g.strip()]
    merged = list(dict.fromkeys(list(groups) + extras))
    persona = await store.add_persona(
        name=name,
        display_name=display_name.strip() or name,
        role=role.strip(),
        groups=merged,
        sort_order=100,
    )
    if not persona:
        return HTMLResponse(f'<span class="status-err">Could not create persona "{_escape_html(name)}".</span>')
    row = _persona_row_html(persona)
    return HTMLResponse(
        f'<span class="status-ok">Persona "{_escape_html(persona.name)}" created.</span>'
        f'<script>document.getElementById("personas-body")?.insertAdjacentHTML("beforeend", {_json_attr(row)});</script>'
    )


@router.get("/api/personas/{name}/edit")
async def persona_edit_form(name: str):
    store = get_metadata_store()
    persona = await store.get_persona(name)
    if not persona:
        return HTMLResponse("<tr><td colspan='6'>Persona not found</td></tr>")
    all_names = await store.get_acl_group_names()
    # Include any groups the persona has that aren't registered
    for g in persona.groups or []:
        if g not in all_names:
            all_names.append(g)
    n = _escape_html(persona.name)
    checks = _group_checkboxes_html(persona.groups or [], all_names)
    return HTMLResponse(f"""<tr id="persona-row-{n}">
        <form hx-post="/admin/api/personas/{n}/update" hx-target="#persona-row-{n}" hx-swap="outerHTML">
        <td><input type="text" name="display_name" value="{_escape_html(persona.display_name)}" style="width:100%;"></td>
        <td><code>{n}</code></td>
        <td><input type="text" name="role" value="{_escape_html(persona.role)}" style="width:100%;"></td>
        <td>{checks}
            <input type="text" name="extra_groups" placeholder="extra groups (comma-separated)" style="width:100%;margin-top:0.35rem;">
        </td>
        <td>{'Yes' if persona.active else 'No'}</td>
        <td>
            <button type="submit" class="small">Save</button>
            <button type="button" class="small secondary" hx-get="/admin/api/personas/{n}/row" hx-target="#persona-row-{n}" hx-swap="outerHTML">Cancel</button>
        </td>
        </form>
    </tr>""")


@router.get("/api/personas/{name}/row")
async def persona_row(name: str):
    store = get_metadata_store()
    persona = await store.get_persona(name)
    if not persona:
        return HTMLResponse("")
    return HTMLResponse(_persona_row_html(persona))


@router.post("/api/personas/{name}/update")
async def persona_update(
    name: str,
    display_name: str = Form(""),
    role: str = Form(""),
    groups: list[str] = Form(default=[]),
    extra_groups: str = Form(""),
):
    store = get_metadata_store()
    if isinstance(groups, str):
        groups = [groups] if groups else []
    extras = [g.strip() for g in extra_groups.split(",") if g.strip()]
    merged = list(dict.fromkeys(list(groups) + extras))
    persona = await store.update_persona(
        name,
        display_name=display_name.strip() or name,
        role=role.strip(),
        groups=merged,
    )
    if not persona:
        return HTMLResponse("<tr><td colspan='6'>Persona not found</td></tr>")
    return HTMLResponse(_persona_row_html(persona))


@router.post("/api/personas/{name}/active")
async def persona_set_active(name: str, active: str = Form("true")):
    store = get_metadata_store()
    is_active = str(active).strip().lower() in ("true", "1", "on", "yes")
    persona = await store.set_persona_active(name, is_active)
    if not persona:
        return HTMLResponse("<tr><td colspan='6'>Persona not found</td></tr>")
    return HTMLResponse(_persona_row_html(persona))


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
        return HTMLResponse('<span class="status-ok">All document groups are covered by at least one persona.</span>')
    target = await store.get_persona(persona)
    if not target:
        return HTMLResponse(f'<span class="status-err">Persona "{_escape_html(persona)}" not found.</span>')
    merged = list(dict.fromkeys(list(target.groups or []) + uncovered))
    await store.update_persona(target.name, groups=merged)
    # Also register any orphan groups so checkboxes stay complete
    for g in uncovered:
        if not await store.get_acl_group(g):
            await store.add_acl_group(name=g, display_name=g.replace("_", " ").title(),
                                     description="Added while covering persona gaps")
    return HTMLResponse(
        f'<span class="status-ok">Added {len(uncovered)} group(s) to {_escape_html(target.name)}: '
        f'{", ".join(_escape_html(g) for g in uncovered)}. Reload to refresh tables.</span>'
    )


@router.get("/settings")
async def settings_page(request: Request):
    redirect = _require_login(request)
    if redirect:
        return redirect
    return RedirectResponse(url="/admin/settings/security", status_code=307)


@router.get("/settings/{section}", response_class=HTMLResponse)
async def settings_section_page(request: Request, section: str):
    redirect = _require_login(request)
    if redirect:
        return redirect
    if section not in ("security", "models", "retrieval", "system", "maintenance", "answers", "advanced", "profiles"):
        raise HTTPException(status_code=404)
    ctx = {"settings": settings, "active": section}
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
        usage = await store.document_acl_group_usage()
        orphans = await store.discover_orphan_acl_groups()
        uncovered = await store.uncovered_document_groups()
        api_apps = await store.list_api_applications(active_only=False)
        api_keys_by_app: dict[int, list] = {}
        for app in api_apps:
            api_keys_by_app[app.id] = await store.list_api_keys_for_app(app.id, include_revoked=True)
        ctx.update({
            "acl_groups": groups,
            "personas": personas,
            "acl_usage": usage,
            "orphan_groups": orphans,
            "uncovered_groups": uncovered,
            "all_group_names": [g.name for g in groups if g.active],
            "api_apps": api_apps,
            "api_keys_by_app": api_keys_by_app,
        })
    return templates.TemplateResponse(request, f"settings_{section}.html", ctx)



def _apply_settings_update(form) -> dict:
    from src.admin.settings_catalog import prepare_update, apply_live
    values = prepare_update(form)
    apply_live(values)
    return values


@router.post("/api/settings")
async def save_settings(request: Request):
    from src.admin.settings_catalog import prepare_update, persist_settings, apply_live, RESTART_FIELDS
    from pydantic import ValidationError
    try:
        values = prepare_update(await request.form())
    except ValidationError as exc:
        # Do not include invalid submitted values, which may be credentials.
        fields = ", ".join(sorted({str(e["loc"][0]) for e in exc.errors()}))
        return HTMLResponse(f'<div class="status-err" role="alert">Invalid settings: {_escape_html(fields)}. Check the field type and limits.</div>', status_code=422)
    except ValueError as exc:
        return HTMLResponse(f'<div class="status-err" role="alert">{_escape_html(str(exc))}</div>', status_code=422)
    pending = [k for k in RESTART_FIELDS if values[k] != getattr(settings, k)]
    persist_settings(values)
    apply_live(values)
    if not settings.ssl_verify:
        from src.main import apply_ssl_verify_setting
        apply_ssl_verify_setting()
    note = " Restart Sauron to apply: " + ", ".join(sorted(pending)) + "." if pending else " Changes are active."
    from src.config import diagram_environment_values
    overrides = diagram_environment_values()
    if overrides:
        note += " Environment values override the saved diagram fallbacks: " + ", ".join(sorted(k.upper() for k in overrides)) + "."
    return HTMLResponse('<div class="status-ok" role="status">Settings saved.' + _escape_html(note) + '</div>')


@router.get("/api/settings/embedding-status")
async def embedding_status():
    from src.ingestion.embedding_isolation import embedding_worker_status
    status = embedding_worker_status()
    last = status["last_request"]
    text = (f"Worker: {status['state']}. Available thread configuration: "
            f"{status['effective_threads']} CPU / {status['effective_interop_threads']} inter-op.")
    if last:
        text += (f" Last successful request: {last['passages']} passages, batch {last['batch_size']}, "
                 f"{last['threads']} CPU / {last['interop']} inter-op threads; "
                 f"{last['seconds']} seconds, {last['passages_per_second']} passages/sec. "
                 f"Queue wait: {last['queue_seconds']} seconds. "
                 + ("Reused warm model." if last['reused'] else "Included cold model loading."))
        if last.get('requested_batch_size', last['batch_size']) != last['batch_size']:
            text += f" Automatic memory limit: requested batch {last['requested_batch_size']}, effective batch {last['batch_size']}."
        if last.get('memory_retries'):
            text += f" Recovered after {last['memory_retries']} memory retry/retries."
    return HTMLResponse('<p role="status">' + _escape_html(text) + '</p>')


@router.post("/api/settings/list-llm-models")
async def list_llm_models(vllm_base_url: str = Form(""), vllm_api_key: str = Form(""),
                          vllm_model_name: str = Form("")):
    url = vllm_base_url or settings.vllm_base_url
    key = vllm_api_key or settings.vllm_api_key
    chosen = vllm_model_name or settings.vllm_model_name
    try:
        import requests as req
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        resp = req.get(f'{url}/models', headers=headers, timeout=10, verify=settings.ssl_verify)
        model_ids = [m['id'] for m in resp.json().get('data', [])]
        if not model_ids:
            return HTMLResponse('<select name="vllm_model_name" id="vllm_model_name"><option value="">No models found</option></select>')
        # Keep the current choice: a refresh must not quietly pick another model.
        options = "".join(
            f'<option value="{_escape_html(m)}"{" selected" if m == chosen else ""}>{_escape_html(m)}</option>'
            for m in model_ids)
        return HTMLResponse(f'<select name="vllm_model_name" id="vllm_model_name">{options}</select>')
    except Exception as e:
        return HTMLResponse(f'<select name="vllm_model_name" id="vllm_model_name"><option value="">Error: {_escape_html(e)}</option></select>')


@router.post("/api/settings/list-embedding-models")
async def list_embedding_models(embedding_api_url: str = Form("")):
    url = embedding_api_url or settings.embedding_api_url
    try:
        import requests as req
        resp = req.get(f'{url}/models', timeout=10, verify=settings.ssl_verify)
        model_ids = [m['id'] for m in resp.json().get('data', [])]
        if not model_ids:
            return HTMLResponse('<select name="embedding_model_name" id="embedding_model_name"><option value="">No models found</option></select>')
        options = "".join(f'<option value="{m}">{m}</option>' for m in model_ids)
        return HTMLResponse(f'<select name="embedding_model_name" id="embedding_model_name">{options}</select>')
    except Exception as e:
        return HTMLResponse(f'<select name="embedding_model_name" id="embedding_model_name"><option value="">Error: {e}</option></select>')


@router.post("/api/settings/reconcile")
async def run_reconciliation():
    import asyncio
    from src.knowledge.reconciler import reconcile_entities, get_reconciliation_status
    status = get_reconciliation_status()
    if status.running:
        return HTMLResponse('<span style="color:#2563eb;">Reconciliation already running...</span>')
    # Run in background so UI can poll for progress
    asyncio.create_task(reconcile_entities(get_metadata_store()))
    return HTMLResponse('<span style="color:#2563eb;">Starting reconciliation...</span>')


@router.post("/api/settings/reconcile-stop")
async def stop_reconciliation_endpoint():
    from src.knowledge.reconciler import stop_reconciliation, get_reconciliation_status
    status = get_reconciliation_status()
    if status.running:
        stop_reconciliation()
        return HTMLResponse('<span style="color:#b45309;">Stopping after current pair...</span>')
    return HTMLResponse('<span>Not running.</span>')


@router.get("/api/settings/reconcile-status")
async def reconcile_status():
    from src.knowledge.reconciler import get_reconciliation_status
    status = get_reconciliation_status()

    # Terminal states — no further polling needed
    if status.done and status.stop_requested:
        return HTMLResponse(
            f'<span style="color:#b45309;">Stopped. Auto-merged: {status.auto_merged}, '
            f'Proposed: {status.proposed}, '
            f'LLM-checked: {status.scanned}, Skipped: {status.skipped}</span>'
        )

    if status.done:
        return HTMLResponse(
            f'<span class="status-ok">Done. Auto-merged: {status.auto_merged}, '
            f'Proposed for review: {status.proposed}, '
            f'LLM-checked: {status.scanned}, Skipped: {status.skipped}</span>'
        )

    if not status.running:
        return HTMLResponse('<span style="color:#666;">Idle</span>')

    # Active — keep polling
    pair_display = status.current_pair
    if len(pair_display) > 60:
        pair_display = pair_display[:57] + "..."

    stopping = ' <span style="color:#b45309;">(stopping...)</span>' if status.stop_requested else ''

    return HTMLResponse(
        f'<div hx-get="/admin/api/settings/reconcile-status" hx-trigger="every 2s" hx-swap="outerHTML">'
        f'<span style="color:#2563eb; font-weight:600;">{status.progress_pct}%</span> '
        f'({status.scanned + status.skipped + status.auto_merged}/{status.total_pairs} pairs) '
        f'&mdash; merged: {status.auto_merged}, proposed: {status.proposed}, checked: {status.scanned}{stopping}<br>'
        f'<span style="font-size:0.85rem; color:#666;">Comparing: {pair_display}</span>'
        f'</div>'
    )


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
        return HTMLResponse(f'<span class="status-err">{_escape_html(model)} failed: {_escape_html(e)}</span>')
    note = f" It doesn't accept {', '.join(refused)}, so Sauron leaves that out." if refused else ""
    return HTMLResponse(f'<span class="status-ok">{_escape_html(model)} answered in '
                        f'{time.monotonic() - started:.1f}s.{note}</span>')


@router.post("/api/settings/test-embedding")
async def test_embedding_connection(
    embedding_mode: str = Form(""),
    embedding_api_url: str = Form(""),
    embedding_model_name: str = Form(""),
):
    mode = embedding_mode or settings.embedding_mode
    url = embedding_api_url or settings.embedding_api_url
    model_name = embedding_model_name or settings.embedding_model_name
    try:
        if mode == "api":
            import requests as req
            resp = req.post(f'{url}/embeddings', json={"model": model_name, "input": ["test"]}, timeout=10, verify=settings.ssl_verify)
            dim = len(resp.json()['data'][0]['embedding'])
            return HTMLResponse(f'<span class="status-ok">Connected to {url}. Model: {model_name}, Dimension: {dim}</span>')
        else:
            from sentence_transformers import SentenceTransformer
            model = SentenceTransformer(model_name, device="cpu", trust_remote_code=True)
            dim = model.get_embedding_dimension() if hasattr(model, 'get_embedding_dimension') else model.get_sentence_embedding_dimension()
            return HTMLResponse(f'<span class="status-ok">Loaded locally. Model: {model_name}, Dimension: {dim}</span>')
    except Exception as e:
        return HTMLResponse(f'<span class="status-err">Failed: {e}</span>')


@router.get("/api/settings/query-metrics")
async def query_metrics_dashboard():
    """Return query performance metrics summary."""
    from src.db.models import QueryMetrics
    from sqlalchemy import select, func
    store = get_metadata_store()
    try:
        async with store.session_factory() as session:
            # Recent queries
            result = await session.execute(
                select(QueryMetrics).order_by(QueryMetrics.created_at.desc()).limit(50)
            )
            rows = list(result.scalars().all())

            if not rows:
                return HTMLResponse("<p>No query metrics yet. Run some queries in the playground to collect data.</p>")

            # Summary stats
            total = len(rows)
            non_cache = [r for r in rows if not r.cache_hit]
            avg_precision = sum(r.map_precision for r in non_cache) / len(non_cache) if non_cache else 0
            avg_time = sum(r.total_time_seconds for r in non_cache) / len(non_cache) if non_cache else 0
            avg_docs_read = sum(r.docs_map_read for r in non_cache) / len(non_cache) if non_cache else 0
            avg_docs_cited = sum(r.docs_cited for r in non_cache) / len(non_cache) if non_cache else 0
            cache_hits = sum(1 for r in rows if r.cache_hit)

            summary = f"""<div style="display:grid; grid-template-columns:repeat(5,1fr); gap:1rem; margin-bottom:1rem;">
                <div><strong>{total}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Total Queries</span></div>
                <div><strong>{avg_precision:.0%}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Avg MAP Precision</span></div>
                <div><strong>{avg_time:.1f}s</strong><br><span style="font-size:0.8rem; color:#6b7280;">Avg Query Time</span></div>
                <div><strong>{avg_docs_read:.0f}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Avg Docs MAP'd</span></div>
                <div><strong>{cache_hits}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Cache Hits</span></div>
            </div>"""

            # Feedback stats
            try:
                from src.db.models import QueryFeedback
                fb_result = await session.execute(select(QueryFeedback))
                fb_rows = list(fb_result.scalars().all())
                fb_total = len(fb_rows)
                fb_cited = sum(1 for r in fb_rows if r.was_cited)
                fb_relevant = sum(1 for r in fb_rows if r.was_in_map_reduce and not r.was_cited)
                fb_irrelevant = sum(1 for r in fb_rows if not r.was_in_map_reduce)
                fb_unique_queries = len({r.query_hash for r in fb_rows})
                fb_unique_docs = len({r.doc_id for r in fb_rows})

                if fb_total > 0:
                    summary += f"""<div style="display:grid; grid-template-columns:repeat(5,1fr); gap:1rem; margin-bottom:1rem; padding-top:0.5rem; border-top:1px solid #e5e7eb;">
                        <div><strong>{fb_total}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Feedback Records</span></div>
                        <div><strong>{fb_unique_queries}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Unique Queries</span></div>
                        <div><strong>{fb_unique_docs}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Unique Docs Seen</span></div>
                        <div><strong>{fb_cited}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Cited Signals</span></div>
                        <div><strong>{fb_irrelevant}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Irrelevant Signals</span></div>
                    </div>"""
            except Exception:
                pass

            # Strategy memory stats
            try:
                from src.db.models import StrategyMemory
                from collections import Counter
                sm_result = await session.execute(select(StrategyMemory))
                sm_rows = list(sm_result.scalars().all())
                if sm_rows:
                    patterns = len({r.query_pattern for r in sm_rows})
                    strategies = Counter(r.query_type or r.strategy_used for r in sm_rows)
                    top_strategy = strategies.most_common(1)[0] if strategies else ("—", 0)
                    summary += f"""<div style="display:grid; grid-template-columns:repeat(3,1fr); gap:1rem; margin-bottom:1rem; padding-top:0.5rem; border-top:1px solid #e5e7eb;">
                        <div><strong>{len(sm_rows)}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Strategy Records</span></div>
                        <div><strong>{patterns}</strong><br><span style="font-size:0.8rem; color:#6b7280;">Unique Patterns</span></div>
                        <div><strong>{top_strategy[0]} ({top_strategy[1]}x)</strong><br><span style="font-size:0.8rem; color:#6b7280;">Most Used Strategy</span></div>
                    </div>"""
            except Exception:
                pass

        # Recent queries table
        table_rows = ""
        for r in rows[:20]:
            precision = f"{r.map_precision:.0%}" if r.docs_map_read > 0 else "—"
            strategy = r.query_type or r.strategy_used or "—"
            table_rows += f"""<tr>
                <td style="max-width:300px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">{r.query_text[:80]}</td>
                <td>{strategy}</td>
                <td>{'Cache' if r.cache_hit else f'{r.docs_map_read}→{r.docs_relevant}→{r.docs_cited}'}</td>
                <td>{precision}</td>
                <td>{r.total_time_seconds}s</td>
                <td>{r.created_at.strftime('%m-%d %H:%M') if r.created_at else ''}</td>
            </tr>"""

        table = f"""<table style="font-size:0.85rem;">
            <thead><tr><th>Query</th><th>Strategy</th><th>Docs (MAP→Rel→Cited)</th><th>Precision</th><th>Time</th><th>When</th></tr></thead>
            <tbody>{table_rows}</tbody>
        </table>"""

        return HTMLResponse(summary + table)
    except Exception as e:
        return HTMLResponse(f"<p>Error loading metrics: {e}</p>")


@router.post("/api/settings/purge-cache")
async def purge_query_cache():
    from src.retrieval.query_cache import cache_purge
    count = cache_purge()
    return HTMLResponse(f'<span class="status-ok">Purged {count} cached results.</span>')


@router.get("/api/settings/cache-stats")
async def cache_stats():
    from src.retrieval.query_cache import cache_stats
    stats = cache_stats()
    return HTMLResponse(f'{stats["entries"]} cached results')


@router.post("/api/settings/purge-knowledge-graph")
async def purge_knowledge_graph():
    """Delete all LightRAG knowledge graph data and reinitialize."""
    # Refuse while ingestion is in flight: a running pipeline holds the old
    # in-memory LightRAG instance and would re-flush its state into the
    # freshly-recreated directory, silently restoring the data we just deleted.
    if ingest_queue.has_active_jobs():
        return HTMLResponse(
            '<span style="color:#c00;">Cannot purge while ingestion is in progress — '
            'an in-flight job would re-write deleted graph data. '
            'Wait for ingestion to finish, then retry.</span>'
        )
    from src.knowledge.graph_rag import hard_purge_lightrag
    await hard_purge_lightrag(reason="admin settings purge")
    return HTMLResponse('<span class="status-ok">Knowledge graph purged. It will rebuild as documents are re-ingested.</span>')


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
        return HTMLResponse(
            '<span style="color:#c00;">Cannot purge orphans while ingestion is in progress. '
            'Wait for it to finish, then retry.</span>'
        )

    store = get_metadata_store()
    docs = await store.list_documents()
    meta_ids = {d.doc_id for d in docs}
    vector_store = get_vector_store()
    try:
        tbl = vector_store.table.to_pandas()
    except Exception as e:
        return HTMLResponse(f'<span style="color:#c00;">Could not read vector store: {e}</span>')
    if "doc_id" not in tbl.columns or len(tbl) == 0:
        return HTMLResponse('<span class="status-ok">No chunks present; nothing to purge.</span>')

    status, orphan_ids = plan_orphan_purge(meta_ids, set(tbl["doc_id"].unique()), ingestion_active=False)
    if status == "refused_empty_metadata":
        return HTMLResponse(
            '<span style="color:#c00;">Refusing to purge: metadata has 0 documents, so every chunk '
            'would be treated as an orphan. If you intend to wipe everything, use a full reset instead.</span>'
        )
    if not orphan_ids:
        return HTMLResponse('<span class="status-ok">No orphaned chunks found.</span>')

    deleted = 0
    for did in sorted(orphan_ids):
        deleted += int((tbl["doc_id"] == did).sum())
        vector_store.delete_by_doc_id(did)
    return HTMLResponse(
        f'<span class="status-ok">Purged {deleted} orphaned chunk(s) across {len(orphan_ids)} '
        f'document(s) that had no metadata record.</span>'
    )


@router.post("/api/settings/purge-feedback")
async def purge_feedback():
    """Clear all feedback and metrics data to start fresh."""
    from src.db.models import QueryFeedback, QueryMetrics
    from sqlalchemy import delete
    store = get_metadata_store()
    async with store.session_factory() as session:
        await session.execute(delete(QueryFeedback))
        await session.execute(delete(QueryMetrics))
        await session.commit()
    return HTMLResponse('<span class="status-ok">Feedback and metrics data cleared.</span>')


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
        return HTMLResponse('<span class="status-ok">All documents already have metadata.</span>')

    async def _backfill():
        from src.ingestion.metadata_extractor import extract_metadata
        from src.ingestion.embedder import embed_texts
        vs = get_vector_store()
        from src.retrieval.models import ChunkMetadata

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
                    vectors = await asyncio.to_thread(embed_texts, [doc_context])
                    if vectors:
                        meta = ChunkMetadata(
                            doc_id=doc.doc_id, filename=doc.filename, doc_type=doc.doc_type,
                            chunk_index=-1, start_char=0, acl_groups=doc.acl_groups,
                            category=doc.category, chunk_size_tier="summary",
                        )
                        await asyncio.to_thread(vs.upsert, texts=[doc_context], vectors=vectors, metadatas=[meta])
            except Exception as e:
                logging.getLogger(__name__).warning(f"Backfill failed for {doc.filename}: {e}")

    asyncio.create_task(_backfill())
    return HTMLResponse(f'<span style="color:#2563eb;">Backfilling metadata for {len(missing)} documents in background...</span>')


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
        return HTMLResponse('<span class="status-err">Wait for ingestion or figure backfill before creating a backup.</span>', status_code=409)
    if _backup_status["state"] == "running":
        return HTMLResponse('<span style="color:#f59e0b;">Backup already in progress.</span>')

    _backup_status["state"] = "running"
    _backup_status["message"] = "Starting..."

    async def _run_backup():
        import tarfile, time as _time

        backup_dir = Path("backups")
        backup_dir.mkdir(exist_ok=True)
        timestamp = _time.strftime("%Y%m%d-%H%M%S")
        backup_name = f"sauron-backup-{timestamp}.tar.gz"
        backup_path = backup_dir / backup_name

        try:
            if writes_active() or ingest_queue.has_active_jobs():
                raise RuntimeError("Ingestion started before backup creation; retry when idle")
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
            _backup_status["message"] = f"Compressing 0/{total} files..."

            with tarfile.open(str(backup_path), "w:gz") as tar:
                if data_dir.exists():
                    count = 0
                    for f in all_files:
                        from src.admin.backup import add_backup_file
                        add_backup_file(tar, f)
                        count += 1
                        if count % 100 == 0:
                            _backup_status["message"] = f"Compressing {count}/{total} files..."

                env_file = Path(".env")
                if env_file.exists():
                    tar.add(str(env_file), arcname=".env")

            size_mb = backup_path.stat().st_size / (1024 * 1024)
            _backup_status["state"] = "done"
            _backup_status["message"] = f"Backup created: {backup_name} ({size_mb:.1f} MB)"
        except Exception as e:
            _backup_status["state"] = "error"
            _backup_status["message"] = f"Backup failed: {e}"

    asyncio.create_task(_run_backup())
    return HTMLResponse('<span style="color:#2563eb;">Backup started...</span>')


@router.get("/api/backup/status")
async def backup_status():
    """Return current backup status as HTML."""
    state = _backup_status["state"]
    msg = _backup_status["message"]
    if state == "running":
        return HTMLResponse(f'<span style="color:#2563eb; font-weight:600;">{msg}</span>')
    elif state == "done":
        _backup_status["state"] = "idle"
        return HTMLResponse(f'<span class="status-ok">{msg}</span>')
    elif state == "error":
        _backup_status["state"] = "idle"
        return HTMLResponse(f'<span class="status-err">{msg}</span>')
    return HTMLResponse("")


@router.get("/api/backup/list")
async def list_backups():
    """List available backups."""
    backup_dir = Path("backups")
    if not backup_dir.exists():
        return HTMLResponse("<p>No backups yet.</p>")

    backups = sorted(backup_dir.glob("sauron-backup-*.tar.gz"), reverse=True)
    if not backups:
        return HTMLResponse("<p>No backups yet.</p>")

    rows = ""
    for b in backups:
        size_mb = b.stat().st_size / (1024 * 1024)
        name = b.name
        rows += f"""<tr>
            <td>{name}</td>
            <td>{size_mb:.1f} MB</td>
            <td>
                <a href="/admin/api/backup/download/{name}" class="small" style="text-decoration:none;">Download</a>
                <button class="small" hx-post="/admin/api/backup/delete/{name}" hx-target="#backup-list" hx-swap="innerHTML" hx-confirm="Delete {name}?" style="margin-left:0.25rem;">Delete</button>
            </td>
        </tr>"""

    return HTMLResponse(f"""<table>
        <thead><tr><th>Backup</th><th>Size</th><th>Actions</th></tr></thead>
        <tbody>{rows}</tbody>
    </table>""")


@router.get("/api/backup/download/{filename}")
async def download_backup(filename: str):
    """Download a backup file."""
    from fastapi.responses import FileResponse
    import re

    # Sanitize filename
    if not re.match(r'^sauron-backup-[\d-]+\.tar\.gz$', filename):
        return HTMLResponse('<span class="status-err">Invalid filename.</span>', status_code=400)

    backup_path = Path("backups") / filename
    if not backup_path.exists():
        return HTMLResponse('<span class="status-err">Backup not found.</span>', status_code=404)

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
        return HTMLResponse('<span class="status-err">Invalid filename.</span>', status_code=400)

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
                return HTMLResponse('<span class="status-err">Invalid backup: no data/ directory found.</span>')

            # Safety: reject paths that escape the current directory
            for m in members:
                if m.startswith("/") or ".." in m:
                    return HTMLResponse(f'<span class="status-err">Invalid backup: unsafe path {m}</span>')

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
        return HTMLResponse(
            f'<span class="status-ok">Restored from {backup_file.filename} ({size_mb:.1f} MB). '
            f'Previous data saved to data.pre-restore/. Restart the server to apply.</span>'
        )
    except Exception as e:
        return HTMLResponse(f'<span class="status-err">Restore failed: {e}</span>')


# Nested router inherits the parent admin authentication/origin dependencies.
from src.admin.profile_routes import router as answer_profile_router
router.include_router(answer_profile_router)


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
        css = 'status-ok' if cap['supported'] else 'status-err'
        return HTMLResponse(f'<div class="{css}" role="status">{_escape_html(detail)}</div>')
    except ReasoningConfigurationError as exc:
        return HTMLResponse(f'<div class="status-err" role="alert">{_escape_html(str(exc))}</div>', status_code=200)
