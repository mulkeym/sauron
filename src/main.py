import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from src.admin.assets import Assets
from src.api.routes_auth import router as auth_router
from src.api.routes_ingest import (
    router as ingest_router,
    get_metadata_store,
    get_schema_registry,
    get_vector_store,
)
from src.api.routes_query import router as query_router
from src.admin.routes import router as admin_router
from src.api.routes_openai_compat import router as openai_compat_router
from src.config import settings
from src.retrieval.services import NotAvailable
from src.auth.http import EndpointAuthenticationMiddleware

from src.ssl_config import apply_ssl_verify_setting

# Apply at import so early clients honor data/settings.json / env.
apply_ssl_verify_setting()

ADMIN_STATIC = Path(__file__).parent / "admin" / "static"

async def _repair_permissions(store) -> None:
    """Restore row ACLs after old admin edits or an interrupted permission update,
    before accepting queries. No re-embedding or document re-ingestion needed."""
    repaired = 0
    for doc in await store.list_documents():
        repaired += await asyncio.to_thread(get_vector_store().synchronize_document_acl,
                                            doc.doc_id, doc.acl_groups or [])
    if repaired:
        logging.getLogger(__name__).info("Repaired vector permissions for %s documents", repaired)


async def _reconcile_graph(store) -> None:
    """Crash recovery: LightRAG resumes PENDING/PROCESSING/FAILED docs on the
    next ainsert. Drop any rows that no longer exist in SAURON metadata so a
    killed mid-KG import cannot resurrect deleted PDFs beside new uploads."""
    try:
        from src.knowledge.graph_rag import reconcile_lightrag_with_metadata, get_lightrag
        docs = await store.list_documents()
        live = {d.doc_id for d in docs if getattr(d, "doc_id", None)}
        result = await reconcile_lightrag_with_metadata(live)
        logging.getLogger(__name__).info(f"LightRAG startup reconcile: {result}")
        if live:
            await get_lightrag()
    except Exception as e:
        logging.getLogger(__name__).warning(f"LightRAG init/reconcile deferred: {e}")


async def _open_index(store, patience: float = 20) -> asyncio.Task:
    """Check that the index fits the embedding model, then open it for questions.

    That is usually quick. If the vectors have to be computed again or the embedding service
    doesn't answer, the control panel must be reachable meanwhile, so the rest goes on in the
    task returned."""
    from src.retrieval import index_model
    index_model.starting()

    async def open_up():
        await index_model.prepare(get_vector_store(), store, lambda: _repair_permissions(store))
        await _reconcile_graph(store)

    task = asyncio.create_task(open_up())
    await asyncio.wait({task}, timeout=patience)
    if task.done() or index_model.progress()["state"] == index_model.READY:
        await task
    return task


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = get_metadata_store()
    await store.init()
    from src.auth.emergency import first_password
    first_password(store)
    from src.sso import environment
    await environment.apply(store)
    await store.interrupt_uploads()
    from src.figures.storage import FigureStore
    await FigureStore().reconcile(store)
    opening = await _open_index(store)
    # Load persisted table schemas into the in-memory registry
    try:
        from src.api.routes_ingest import get_schema_registry
        from src.ingestion.tabular_ingest import populate_schema_registry
        n = await populate_schema_registry(store, get_schema_registry())
        logging.getLogger(__name__).info(f"Loaded {n} persisted table schema(s) into the registry")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Schema registry load deferred: {e}")
    # Load persisted table hints into the in-memory hint store
    try:
        from src.api.routes_ingest import get_hint_store
        from src.ingestion.tabular_ingest import populate_hint_store
        hn = await populate_hint_store(store, get_hint_store())
        logging.getLogger(__name__).info(f"Loaded {hn} table hint(s) into the hint store")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Hint store load deferred: {e}")
    from src.audit.activity import forget_old_questions
    forgetting = asyncio.create_task(forget_old_questions(store))
    try:
        yield
    finally:
        forgetting.cancel()
        opening.cancel()
        from src.ingestion.queue import ingest_queue
        await ingest_queue.stop_worker()
        from src.ingestion.embedding_isolation import shutdown_embedding_worker
        await asyncio.to_thread(shutdown_embedding_worker)

def create_app() -> FastAPI:
    mcp_http_app = None
    app_lifespan = lifespan
    if settings.mcp_enabled:
        from fastmcp.utilities.lifespan import combine_lifespans
        from src.mcp.agent_registry import AgentRegistry
        from src.mcp.http import add_mcp_http_route, create_mcp_http_app
        from src.mcp.server import create_mcp_server

        mcp_server = create_mcp_server(
            vector_store=get_vector_store(),
            schema_registry=get_schema_registry(),
            metadata_store=get_metadata_store(),
            agent_registry=AgentRegistry(),
        )
        mcp_http_app = create_mcp_http_app(mcp_server)
        app_lifespan = combine_lifespans(lifespan, mcp_http_app.lifespan)

    app = FastAPI(
        title="SAURON",
        description="Structured Agentic Unified Retrieval Over Networks",
        version="0.1.0",
        lifespan=app_lifespan,
    )

    # Gate every route, including docs, health, token issuance, and mounted MCP.
    # CORS is added last so it can answer preflight without invoking endpoints.
    app.add_middleware(EndpointAuthenticationMiddleware)

    # Allow browser demos (e.g. Vite on :5173) to call the API cross-origin.
    # Without this, preflight OPTIONS fails with 405 and the browser reports "Failed to fetch".
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ],
        allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
    )

    @app.exception_handler(NotAvailable)
    async def not_available(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.get("/favicon.ico", include_in_schema=False)
    async def tab_icon():
        """For what is opened in a tab by itself, such as a picture. Pages name their icon."""
        return FileResponse(ADMIN_STATIC / "eye.png", media_type="image/png")

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    app.include_router(auth_router)
    app.include_router(ingest_router)
    app.include_router(query_router)
    from src.api.routes_figures import router as figures_router, admin_router as admin_figures_router
    from src.api.routes_sources import router as sources_router
    app.include_router(sources_router)
    app.include_router(figures_router)
    app.include_router(admin_figures_router)
    app.include_router(openai_compat_router)
    app.include_router(admin_router)
    from src.admin.start_routes import router as start_router
    app.include_router(start_router)
    from src.documents_page.routes import router as documents_page_router
    app.include_router(documents_page_router)
    from src.widgets.routes import checking, router as widgets_router
    app.include_router(checking)  # before the addresses with the name of a widget
    app.include_router(widgets_router)
    if ADMIN_STATIC.exists():
        app.mount("/admin/static", Assets(directory=str(ADMIN_STATIC)), name="admin-static")
    if mcp_http_app is not None:
        # Register only the exact MCP path. A root mount would intercept normal
        # FastAPI fallback handling such as the /admin -> /admin/ redirect.
        add_mcp_http_route(app, mcp_http_app)
        app.state.mcp_http_app = mcp_http_app
    return app

app = create_app()
