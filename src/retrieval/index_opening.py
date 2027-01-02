"""Opens the documents for questions: at the start, and again when another embedding model was saved.

The vectors of two models must never meet. So a change lets the files finish that are being read, then the
questions that are being answered, all with the earlier model. Only then does the new one take over.
"""
from __future__ import annotations

import asyncio
import logging

from src.retrieval import index_model

logger = logging.getLogger(__name__)
_store = _loop = None
_tasks: set[asyncio.Task] = set()


def _vectors():
    from src.api.routes_ingest import get_vector_store
    return get_vector_store()


async def _repair_permissions(store) -> None:
    """Restore row ACLs after old admin edits or an interrupted permission update,
    before accepting queries. No re-embedding or document re-ingestion needed."""
    repaired = 0
    for doc in await store.list_documents():
        repaired += await asyncio.to_thread(_vectors().synchronize_document_acl, doc.doc_id, doc.acl_groups or [])
    if repaired:
        logger.info("Repaired vector permissions for %s documents", repaired)


async def _reconcile_graph(store) -> None:
    """Crash recovery: LightRAG resumes PENDING/PROCESSING/FAILED docs on the
    next ainsert. Drop any rows that no longer exist in SAURON metadata so a
    killed mid-KG import cannot resurrect deleted PDFs beside new uploads."""
    try:
        from src.knowledge.graph_rag import reconcile_lightrag_with_metadata, get_lightrag
        docs = await store.list_documents()
        live = {d.doc_id for d in docs if getattr(d, "doc_id", None)}
        result = await reconcile_lightrag_with_metadata(live)
        logger.info("LightRAG reconcile: %s", result)
        if live:
            await get_lightrag()
    except Exception as e:
        logger.warning("LightRAG init/reconcile deferred: %s", e)


async def _open() -> None:
    await index_model.prepare(_vectors(), _store, lambda: _repair_permissions(_store))
    await _reconcile_graph(_store)


def _begin(work) -> asyncio.Task:
    task = asyncio.create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def open_index(store, patience: float = 20) -> None:
    """Check that the index fits the embedding model, then open it for questions.

    That is usually quick. If the vectors have to be computed again or the embedding service doesn't
    answer, the control panel must be reachable meanwhile, so the rest goes on by itself."""
    global _store, _loop
    _store, _loop = store, asyncio.get_running_loop()
    index_model.starting()
    task = _begin(_open())
    await asyncio.wait({task}, timeout=patience)
    if task.done() or index_model.progress()["state"] == index_model.READY:
        await task


async def stop() -> None:
    global _store, _loop
    _store = _loop = None
    tasks = list(_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def change() -> bool:
    """Use the embedding model that was saved. Returns whether there is anything to do; it is done by itself
    from here on. If the index is being prepared already, that work notices the new settings."""
    from src.admin.settings_catalog import newer_embedding
    if not newer_embedding():
        return False
    _leave_the_earlier_model()
    return True


def check_again() -> None:
    """The service gives other vectors than it did, although nobody changed a setting. From any thread."""
    if _loop:
        _loop.call_soon_threadsafe(_leave_the_earlier_model, True)


def _leave_the_earlier_model(anyway: bool = False) -> None:
    if _loop and index_model.progress()["state"] == index_model.READY:
        index_model.wait_for("files")
        _begin(_change(anyway))


async def _change(anyway: bool) -> None:
    from src.admin.settings_catalog import newer_embedding
    for kind in ("files", "questions"):
        index_model.wait_for(kind)
        while index_model.users(kind):
            if not (anyway or newer_embedding()):
                return index_model.reset()  # taken back meanwhile
            await asyncio.sleep(index_model.STEP)
    index_model.starting()
    try:
        from src.knowledge.graph_rag import close_lightrag
        await close_lightrag()  # its files hold vectors too, and it would write the earlier ones back
    except Exception as error:
        logger.warning("The knowledge graph could not be closed: %s", error)
    await _open()
