import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from src import branding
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
    from src.retrieval import index_opening
    await index_opening.open_index(store)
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
    await app.state.agents.fit()
    try:
        yield
    finally:
        forgetting.cancel()
        await index_opening.stop()
        await app.state.agents.stop()
        from src.ingestion.queue import ingest_queue
        await ingest_queue.stop_worker()
        from src.ingestion.embedding_isolation import shutdown_embedding_worker
        await asyncio.to_thread(shutdown_embedding_worker)

def create_app() -> FastAPI:
    app = FastAPI(
        title="SAURON",
        description="Structured Agentic Unified Retrieval Over Networks",
        version="0.1.0",
        lifespan=lifespan,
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
        if branding.picture():
            return branding.answer()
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
    app.get("/admin/static/brand.png", include_in_schema=False)(lambda v="": branding.answer(v))
    if ADMIN_STATIC.exists():
        app.mount("/admin/static", Assets(directory=str(ADMIN_STATIC)), name="admin-static")
    from src.mcp.serving import AgentInterface
    app.state.agents = AgentInterface(app)
    return app

app = create_app()
