"""Deleting a document with everything that was read from it, the same way from every place."""
from __future__ import annotations

import asyncio
import logging

from src.datasets import service

logger = logging.getLogger(__name__)


class GraphNotCleaned(RuntimeError):
    """The document is gone from every answer, but the knowledge graph still has some of it."""


async def delete_document(store, vectors, registry, doc_id: str, who: str) -> str:
    """Returns the file's name. ``who`` is put on record. Repeating a deletion that stopped halfway completes it."""
    from src.ingestion.tabular_ingest import cleanup_spreadsheet_tables
    # Not while a new version of it is being put in place.
    async with service._lock:
        doc = await store.get_document(doc_id)
        await store.delete_document(doc_id, who=who)
        await store.delete_entities_for_doc(doc_id)
        await asyncio.to_thread(vectors.delete_by_doc_id, doc_id)
        await cleanup_spreadsheet_tables(doc_id, store, registry)
    from src.knowledge.graph_rag import reconcile_lightrag_with_metadata
    try:
        await reconcile_lightrag_with_metadata({d.doc_id for d in await store.list_documents()})
    except Exception as error:
        logger.exception("Graph cleanup after deleting %s failed", doc_id)
        raise GraphNotCleaned("The document was removed from search, but knowledge graph cleanup failed. "
                              "Delete it again, or build the graph again on the page Knowledge graph, once the model can be reached.") from error
    return doc.filename if doc is not None else ""
