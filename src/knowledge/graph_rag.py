from __future__ import annotations
"""LightRAG adapter — uses LightRAG's built-in OpenAI adapter for best format compliance."""
import asyncio
import json
import logging
import shutil
from pathlib import Path

import numpy as np
from openai import APIStatusError, Omit

from lightrag import QueryParam
from src.knowledge.resilient_lightrag import FAILURES_KEY, GraphOutputLimit, ResilientLightRAG as LightRAG, plain_reason
from lightrag.base import DocStatus
from lightrag.llm.openai import openai_complete_if_cache
from lightrag.utils import EmbeddingFunc, TruncatedResponse

from src.config import settings
from src.generation.accepted_settings import THINKING_HINT, AcceptedSettings
from src.ingestion.embedder import API_AT_ONCE, API_BATCH
from src.knowledge.kg_format import repair_extraction_format, should_skip_graph

logger = logging.getLogger(__name__)

_rag_instance: LightRAG | None = None
_initialized = False
# Serialize ainsert calls: LightRAG only allows one pipeline worker; concurrent
# ainserts return early with "Request queued" and the caller marks KG complete
# with 0 entities even though extraction never ran for that document.
_insert_lock = asyncio.Lock()
_opening = asyncio.Lock()  # a question can come in while the graph is still being opened

# Default on-disk LightRAG working directory (relative to process cwd).
LIGHTRAG_DIR = Path("data/lightrag")


def plan_orphan_lightrag_docs(
    live_doc_ids: set[str],
    lightrag_doc_ids: set[str],
) -> set[str]:
    """Return LightRAG doc ids that are safe to drop (not in SAURON metadata).

    Crash/close leaves PROCESSING/PENDING rows in LightRAG's doc_status even
    after the admin metadata document was deleted. On the next ainsert LightRAG
    resumes *all* non-processed rows, which is how a deleted PDF reappears as
    "Chunk N of 42" while a small DOCX is ingesting.
    """
    live = {d for d in live_doc_ids if d}
    return {d for d in lightrag_doc_ids if d and d not in live}


async def _llm_func(
    prompt: str,
    system_prompt: str | None = None,
    history_messages: list[dict] | None = None,
    keyword_extraction: bool = False,
    **kwargs,
) -> str:
    """LLM function using LightRAG's built-in OpenAI adapter.

    This adapter has better prompt construction and format enforcement
    than a raw HTTP call, resulting in more reliable entity extraction.
    """
    from src.generation.llm_client import outbound_llm_headers
    extra_headers = dict(kwargs.get("extra_headers") or {})
    extra_headers.update(outbound_llm_headers())
    if not settings.vllm_api_key:
        # The client insists on a key. Leave the header out rather than send a
        # placeholder: gateways that accept no key still reject a made-up one.
        extra_headers["Authorization"] = Omit()
    if extra_headers:
        kwargs["extra_headers"] = extra_headers
    from src.generation.llm_client import _is_reasoning_model
    from src.generation.reasoning import reasoning_parameters, ReasoningConfigurationError
    token_key = "max_completion_tokens" if _is_reasoning_model(settings.vllm_model_name) else "max_tokens"
    requested_limit = kwargs.pop("max_tokens", kwargs.pop("max_completion_tokens", settings.kg_llm_max_output_tokens))
    # Kept apart from kwargs so that one the model refuses can be left out.
    limit = min(int(requested_limit), settings.kg_llm_max_output_tokens)
    adjustable = {token_key: limit}
    kwargs["enable_cot"] = False  # Never index reasoning as source evidence.
    if settings.llm_reasoning_effort != "default":
        kwargs["reasoning_effort"] = settings.llm_reasoning_effort
    if settings.kg_llm_disable_thinking:
        try:
            adjustable.update(await asyncio.to_thread(reasoning_parameters, False, model=settings.vllm_model_name))
        except ReasoningConfigurationError as exc:
            logger.warning("KG thinking could not be explicitly disabled: %s", exc)
    deadline = min(settings.kg_llm_timeout_seconds, settings.vllm_request_timeout)
    request = AcceptedSettings(adjustable, model=settings.vllm_model_name, optional=THINKING_HINT)

    async def ask():
        limits = {k: v for k, v in request.payload.items() if k in ("max_tokens", "max_completion_tokens")}
        controls = {k: v for k, v in request.payload.items() if k not in limits}
        extra_body = {**(kwargs.get("extra_body") or {}), **controls}
        return await openai_complete_if_cache(
            model=settings.vllm_model_name,
            prompt=prompt,
            system_prompt=system_prompt,
            history_messages=history_messages,
            keyword_extraction=keyword_extraction,
            base_url=settings.vllm_base_url,
            api_key=settings.vllm_api_key or "not-needed",
            # Bound the HTTP call so a wedged connection fails fast instead of
            # tying up a LightRAG worker until its (2x) execution-timeout cap.
            timeout=deadline,
            **{**kwargs, **limits, **({"extra_body": extra_body} if extra_body else {})},
        )

    async def ask_accepted():
        while True:
            try:
                answer = await ask()
            except APIStatusError as exc:
                if not request.leave_out(exc.status_code, exc.response.text):
                    raise
                continue
            request.remember()
            return answer

    try:
        result = await asyncio.wait_for(ask_accepted(), timeout=deadline)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"Knowledge graph model call exceeded {deadline}s deadline") from exc
    if isinstance(result, TruncatedResponse):
        # A longer text is then read in halves, see resilient_lightrag. Only for a short one people get to read this.
        raise GraphOutputLimit(f"The model's list about a short text was longer than {limit:,} tokens. Another model may help, or a "
                               "higher limit under Settings, Search and reading, Longest list from one piece")
    if not isinstance(result, str) or not result.strip():
        raise RuntimeError(
            "Knowledge graph model returned no text; check the model server's "
            "reasoning/output configuration and token limit"
        )
    # Small local models occasionally drop a field (e.g. entity type), which
    # makes LightRAG silently discard otherwise-valid records. Repair before
    # the result is parsed (and cached).
    return repair_extraction_format(result)


async def _embed_func(texts: list[str], **kwargs) -> np.ndarray:
    """Embedding function for LightRAG — runs in thread to avoid blocking."""
    from src.ingestion.embedder import embed_texts, _truncate_for_embedding
    truncated = _truncate_for_embedding(texts)
    vectors = await asyncio.to_thread(embed_texts, truncated, "passage")
    return np.array(vectors)


def _detect_embed_dim() -> int:
    """Detect embedding dimension."""
    if settings.embedding_dimension > 0:
        return settings.embedding_dimension
    from src.ingestion.embedder import embed_texts
    vectors = embed_texts(["dimension probe"], mode="passage")
    dim = len(vectors[0])
    settings.embedding_dimension = dim
    return dim


def _safe_concurrency(requested: int) -> int:
    """Return the requested concurrency if memory allows, otherwise back off.

    Each concurrent KG worker needs ~300MB for embedding + buffers.
    The model itself uses ~1.5GB. We need at least 1GB headroom for
    graph serialization and other operations.
    """
    try:
        import psutil
        available_gb = psutil.virtual_memory().available / (1024 ** 3)
        overhead_gb = 2.5  # model + graph + headroom
        per_worker_gb = 0.3
        max_safe = max(1, int((available_gb - overhead_gb) / per_worker_gb))
        if max_safe < requested:
            logger.info(f"KG concurrency: {requested} requested, capped to {max_safe} ({available_gb:.1f}GB available)")
            return max_safe
    except Exception:
        pass
    return requested


def estimate_kg_timeout_seconds(text: str) -> int:
    """Wall-clock budget for one LightRAG ainsert based on text size.

    LightRAG splits on token size then runs one extract LLM call per chunk
    (plus entity merge work). A fixed 10-minute cap is too low for ~100-chunk
    technical PDFs and causes cancel+full-retry thrashing.
    """
    if settings.kg_extract_timeout_seconds and settings.kg_extract_timeout_seconds > 0:
        return int(settings.kg_extract_timeout_seconds)

    chunk_tok = max(200, int(settings.kg_chunk_token_size))
    # ~4 chars/token; account for overlap roughly as 0.9x fewer chunks
    est_chunks = max(1, int(len(text or "") / (chunk_tok * 3.5)))
    concurrency = max(1, _safe_concurrency(settings.llm_concurrency))
    sec = (est_chunks / concurrency) * float(settings.kg_extract_sec_per_chunk)
    sec += 180  # setup, embed, merge, flush buffer
    lo = int(settings.kg_extract_timeout_min_seconds)
    hi = int(settings.kg_extract_timeout_max_seconds)
    budget = int(min(max(sec, lo), hi))
    logger.info(
        f"KG timeout estimate: chars={len(text or '')} est_chunks≈{est_chunks} "
        f"concurrency={concurrency} budget={budget}s"
    )
    return budget


async def get_lightrag() -> LightRAG:
    """Get or create the LightRAG instance."""
    if _rag_instance is not None and _initialized:
        return _rag_instance
    from src.retrieval.index_model import require_ready
    require_ready()  # its files hold vectors too
    async with _opening:
        if _rag_instance is not None and _initialized:
            return _rag_instance
        return await _open_lightrag()


def _from_settings() -> dict:
    """What the settings say about the graph now, as far as it can change while the graph is open."""
    at_once = _safe_concurrency(settings.llm_concurrency)
    return {
        "llm_model_name": settings.vllm_model_name,
        "llm_model_max_async": at_once,
        # Documents and chunks side by side. Embedding in Sauron is serial, so more wouldn't help there.
        "max_parallel_insert": max(1, at_once // 2 if settings.embedding_mode == "local" else at_once),
        # Align LightRAG's per-call LLM timeout with our configured request
        # timeout (worker execution cap is ~2x this) so slow prose chunks have
        # room to finish instead of being killed at the 360s default.
        "default_llm_timeout": max(settings.vllm_request_timeout, settings.kg_llm_timeout_seconds),
        # Larger chunks ⇒ fewer extract LLM calls (main KG speed lever for big PDFs).
        "chunk_token_size": max(200, int(settings.kg_chunk_token_size)),
        "chunk_overlap_token_size": max(0, int(settings.kg_chunk_overlap_token_size)),
    }


async def _open_lightrag() -> LightRAG:
    global _rag_instance, _initialized
    embed_dim, local, wanted = _detect_embed_dim(), settings.embedding_mode == "local", _from_settings()
    logger.info("Initializing LightRAG (embedding dim: %s, %s)", embed_dim, wanted)

    _rag_instance = LightRAG(
        working_dir="data/lightrag",
        llm_model_func=_llm_func,
        **wanted,

        embedding_func=EmbeddingFunc(
            embedding_dim=embed_dim,
            max_token_size=8192,
            func=_embed_func,
        ),
        # Local CPU embedding is not thread-safe (nomic-bert rotary cache corruption).
        # Serialize with max_async=1 for local mode; API servers handle concurrency internally.
        embedding_func_max_async=1 if local else API_AT_ONCE,
        embedding_batch_num=4 if local else API_BATCH,
        default_embedding_timeout=120,

        # Storage — file-based, zero infrastructure
        kv_storage="JsonKVStorage",
        vector_storage="NanoVectorDBStorage",
        graph_storage="NetworkXStorage",
        doc_status_storage="JsonDocStatusStorage",

        # Retrieval
        top_k=30,
        chunk_top_k=5,
        enable_llm_cache=False,  # It would keep the wording of every question for ever. What is read from files has a switch of its own.
    )

    await _rag_instance.initialize_storages()
    _initialized = True
    logger.info("LightRAG initialized successfully")
    return _rag_instance


async def fit() -> None:
    """Take over changed settings. A document that is being added is finished with the earlier ones first."""
    async with _insert_lock:
        rag, wanted = _rag_instance, _from_settings()
        if rag is None or not _initialized or all(getattr(rag, name) == value for name, value in wanted.items()):
            return
        for name, value in wanted.items():
            setattr(rag, name, value)
        pieces = rag.addon_params["chunker"]
        pieces["chunk_token_size"] = wanted["chunk_token_size"]
        pieces["fixed_token"]["chunk_overlap_token_size"] = wanted["chunk_overlap_token_size"]
        for role in list(rag.role_llm_funcs):  # each has a queue of its own. Calls in the earlier ones are finished.
            rag.update_llm_role_config(role, model_func=_llm_func, model=wanted["llm_model_name"],
                                       max_async=wanted["llm_model_max_async"], timeout=wanted["default_llm_timeout"])
        logger.info("The knowledge graph follows changed settings: %s", wanted)


async def close_lightrag() -> None:
    """Close the graph, once nothing is being added to it. The next use opens it again from its files."""
    async with _insert_lock:
        rag = _rag_instance
        if rag is None or not _initialized:
            return
        _reset_singleton()
        await rag.finalize_storages()
        for queue in (*rag.role_llm_funcs.values(), rag.embedding_func.func):
            await queue.shutdown(graceful=True, timeout=10)


async def get_graph_counts() -> tuple[int, int]:
    """Return graph counts; an unreadable graph is not an empty graph."""
    rag = await get_lightrag()
    nodes = await rag.chunk_entity_relation_graph.get_all_nodes()
    edges = await rag.chunk_entity_relation_graph.get_all_edges()
    return len(nodes), len(edges)


async def get_document_graph_counts(doc_id: str) -> tuple[int, int]:
    """Count this document's graph contributions, including shared entities."""
    rag = await get_lightrag()
    entities = await rag.full_entities.get_by_id(doc_id)
    relations = await rag.full_relations.get_by_id(doc_id)
    return (len((entities or {}).get("entity_names") or []),
            len((relations or {}).get("relation_pairs") or []))


async def load_graph_for_ui() -> tuple[list[dict], list[dict]]:
    """Load entities/relationships for the admin Knowledge Graph page.

    Prefers the live in-memory NetworkX graph (accurate during/after imports).
    Falls back to the on-disk GraphML file, which is only flushed when a
    LightRAG insert finishes ``index_done_callback``.
    """
    junk = {"entity_name", "source_entity", "target_entity", "entity_type"}
    entities: list[dict] = []
    relationships: list[dict] = []

    try:
        rag = await get_lightrag()
        nodes = await rag.chunk_entity_relation_graph.get_all_nodes()
        edges = await rag.chunk_entity_relation_graph.get_all_edges()
        for node in nodes:
            name = str(node.get("id") or node.get("entity_id") or "").strip()
            etype = str(
                node.get("entity_type") or node.get("type") or "unknown"
            ).strip()
            if not name or name.lower() in junk or etype in ("UNKNOWN", "entity_type"):
                continue
            entities.append({"name": name, "type": etype})
        for edge in edges:
            src = str(edge.get("source") or "").strip()
            tgt = str(edge.get("target") or "").strip()
            desc = str(
                edge.get("description") or edge.get("keywords") or edge.get("label") or ""
            )
            desc = desc.split("<SEP>")[0].split("&lt;SEP&gt;")[0].strip()[:120]
            if src and tgt and src.lower() not in junk and tgt.lower() not in junk:
                relationships.append({"source": src, "target": tgt, "label": desc})
        if entities or relationships:
            return entities, relationships
    except Exception as e:
        logger.warning(f"Live graph load failed, falling back to GraphML: {e}")

    # Disk fallback, in the same shape
    try:
        import re as re_mod
        from pathlib import Path

        graphml = Path("data/lightrag/graph_chunk_entity_relation.graphml")
        if not graphml.exists():
            return entities, relationships
        content = graphml.read_text()
        for match in re_mod.finditer(
            r'<node id="([^"]+)"[^>]*>.*?<data key="d1">(.*?)</data>',
            content,
            re_mod.DOTALL,
        ):
            name = match.group(1)
            etype = match.group(2).strip()
            if name.lower() not in junk and etype not in ("UNKNOWN", "entity_type"):
                entities.append({"name": name, "type": etype})
        for match in re_mod.finditer(
            r'<edge source="([^"]+)" target="([^"]+)"[^>]*>(.*?)</edge>',
            content,
            re_mod.DOTALL,
        ):
            src, tgt = match.group(1), match.group(2)
            desc_match = re_mod.search(
                r'<data key="d8">(.*?)</data>', match.group(3), re_mod.DOTALL
            )
            desc = ""
            if desc_match:
                desc = (
                    desc_match.group(1)
                    .split("&lt;SEP&gt;")[0]
                    .split("<SEP>")[0]
                    .strip()[:120]
                )
            if src.lower() not in junk and tgt.lower() not in junk:
                relationships.append({"source": src, "target": tgt, "label": desc})
    except Exception as e:
        logger.warning(f"GraphML load failed: {e}")
    return entities, relationships


async def release_pipeline_busy() -> None:
    """Clear LightRAG's pipeline busy flag after a cancelled/timed-out insert.

    Without this, a cancelled ainsert can leave busy=True so later inserts
    only set request_pending and return without extracting entities.
    """
    try:
        from lightrag.kg.shared_storage import get_namespace_data, get_namespace_lock

        rag = await get_lightrag()
        workspace = getattr(rag, "workspace", None) or ""
        pipeline_status = await get_namespace_data(
            "pipeline_status", workspace=workspace
        )
        pipeline_status_lock = get_namespace_lock(
            "pipeline_status", workspace=workspace
        )
        async with pipeline_status_lock:
            if pipeline_status.get("busy"):
                pipeline_status["busy"] = False
                pipeline_status["request_pending"] = False
                pipeline_status["cancellation_requested"] = False
                pipeline_status["latest_message"] = "Pipeline released after timeout/cancel"
                logger.warning("Cleared LightRAG pipeline busy flag after insert cancel/timeout")
        # Persist any partial in-memory graph so the admin UI can see it
        try:
            await rag.chunk_entity_relation_graph.index_done_callback()
        except Exception as e:
            logger.warning(f"Graph flush after timeout failed: {e}")
    except Exception as e:
        logger.warning(f"Could not release LightRAG pipeline: {e}")


def _reset_singleton() -> None:
    global _rag_instance, _initialized
    _rag_instance = None
    _initialized = False


async def _hard_purge_lightrag_unlocked(*, reason: str = "") -> None:
    """Caller must hold ``_insert_lock`` (or guarantee no concurrent ainsert)."""
    try:
        if _rag_instance is not None and _initialized:
            await release_pipeline_busy()
    except Exception:
        pass
    _reset_singleton()
    if LIGHTRAG_DIR.exists():
        shutil.rmtree(str(LIGHTRAG_DIR))
    LIGHTRAG_DIR.mkdir(parents=True, exist_ok=True)
    logger.info(
        "Hard-purged LightRAG storage%s",
        f" ({reason})" if reason else "",
    )


async def hard_purge_lightrag(*, reason: str = "") -> None:
    """Wipe on-disk LightRAG storage and drop the in-memory singleton.

    Holds ``_insert_lock`` so an in-flight ainsert cannot re-flush stale state
    into a freshly emptied directory (the race that recreates deleted PDFs).
    Safe after crash: next get_lightrag() rebuilds empty stores.
    """
    async with _insert_lock:
        await _hard_purge_lightrag_unlocked(reason=reason)


async def forget_questions() -> int:
    """Delete the questions that LightRAG kept when its cache for them was still on."""
    file = LIGHTRAG_DIR / "kv_store_llm_response_cache.json"

    def kept() -> list[str]:
        entries = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
        return [key for key, entry in entries.items() if entry.get("cache_type") in ("keywords", "query")]
    if not (old := await asyncio.to_thread(kept)):
        return 0
    cache = (await get_lightrag()).llm_response_cache
    await cache.delete(old)
    await cache.index_done_callback()
    return len(old)


async def _list_lightrag_doc_statuses(rag: LightRAG) -> dict[str, str]:
    """Read all statuses using the bulk API supported by LightRAG 1.5.7.

    Read failures must propagate: an unreadable status store is not an empty
    corpus. Include every enum value, including new parsing/analysis stages.
    """
    docs = await rag.doc_status.get_docs_by_statuses(list(DocStatus))
    out: dict[str, str] = {}
    for doc_id, meta in (docs or {}).items():
        status = meta.get("status") if isinstance(meta, dict) else getattr(meta, "status", None)
        out[str(doc_id)] = str(getattr(status, "value", status) or "unknown")
    return out


async def list_lightrag_doc_ids() -> dict[str, str]:
    """Return {doc_id: status_value} for every document in LightRAG doc_status."""
    if not (LIGHTRAG_DIR / "kv_store_doc_status.json").exists() and _rag_instance is None:
        return {}
    rag = await get_lightrag()
    return await _list_lightrag_doc_statuses(rag)


async def incomplete_documents() -> dict[str, dict]:
    """The documents that the graph lacks, as a whole or in part: how many parts, and the first reason."""
    if not (LIGHTRAG_DIR / "kv_store_doc_status.json").exists() and _rag_instance is None:
        return {}
    rag = await get_lightrag()
    found = {}
    for doc_id, row in (await rag.doc_status.get_docs_by_statuses([s for s in DocStatus if s != DocStatus.PROCESSED])).items():
        row = row if isinstance(row, dict) else vars(row)
        failures = (row.get("metadata") or {}).get(FAILURES_KEY) or {}
        found[doc_id] = {"missing": len(failures), "parts": row.get("chunks_count") or 0,
                         "reason": plain_reason(next(iter(failures.values()), "") or row.get("error_msg") or "")[:300]}
    return found


async def _forget_replies(rag: LightRAG, doc_id: str) -> None:
    """LightRAG itself forgets only replies about pieces that were read to the end. The others name what the document does too."""
    cache = rag.llm_response_cache
    if left := [key for key, entry in cache._data.items() if str(entry.get("chunk_id") or "").startswith(f"{doc_id}-chunk-")]:
        await cache.delete(left)
        await cache.index_done_callback()


async def _delete_lightrag_doc(rag: LightRAG, doc_id: str, *, clear_cache: bool = True) -> bool:
    """Check LightRAG's result and persisted status; a returned failure is not success."""
    try:
        kwargs = {"delete_llm_cache": True} if clear_cache else {}
        result = await asyncio.wait_for(rag.adelete_by_doc_id(doc_id, **kwargs), timeout=120)
        status = result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
        if status not in ("success", "not_found"):
            raise RuntimeError(f"LightRAG deletion returned {status or 'no status'}: {result}")
        if await rag.doc_status.get_by_id(doc_id) is not None:
            raise RuntimeError("LightRAG document status still exists after deletion")
        if clear_cache:
            await _forget_replies(rag, doc_id)
        return True
    except asyncio.TimeoutError:
        logger.warning(f"LightRAG delete timed out for {doc_id}")
    except Exception as e:
        logger.warning(f"LightRAG delete failed for {doc_id}: {e}")
    return False


async def reconcile_lightrag_with_metadata(
    live_doc_ids: set[str],
    *,
    extra_keep: set[str] | None = None,
) -> dict:
    """Drop LightRAG docs that are not in SAURON metadata (crash/orphan cleanup).

    - No live docs → hard purge (fast path when corpus is empty).
    - Else delete each orphan via adelete_by_doc_id (rebuilds shared entities).
    - Always clears a stuck pipeline busy flag afterward.

    ``extra_keep`` is for the document currently being inserted (may not be in
    metadata yet when KG runs mid-ingest).
    """
    keep = {d for d in live_doc_ids if d} | {d for d in (extra_keep or set()) if d}

    async with _insert_lock:
        if not keep:
            await _hard_purge_lightrag_unlocked(reason="no live documents in metadata")
            return {"action": "hard_purge", "orphans_removed": 0, "kept": 0}

        # Ensure we can read status even if never initialized this process
        rag = await get_lightrag()
        try:
            await release_pipeline_busy()
        except Exception:
            pass

        present = await list_lightrag_doc_ids()
        orphans = plan_orphan_lightrag_docs(keep, set(present))
        removed = 0
        for doc_id in sorted(orphans):
            status = present.get(doc_id, "?")
            logger.info(
                f"KG reconcile: removing orphan LightRAG doc {doc_id} (status={status})"
            )
            if not await _delete_lightrag_doc(rag, doc_id):
                raise RuntimeError(f"Knowledge graph cleanup failed for {doc_id}; retry cleanup before re-ingesting")
            removed += 1

        if removed:
            try:
                await rag.chunk_entity_relation_graph.index_done_callback()
            except Exception as e:
                logger.warning(f"Graph flush after reconcile failed: {e}")

        logger.info(
            f"KG reconcile: removed {removed}/{len(orphans)} orphans; "
            f"keeping {len(keep)} live id(s); had {len(present)} LightRAG doc(s)"
        )
        return {
            "action": "reconcile",
            "orphans_removed": removed,
            "orphans_found": len(orphans),
            "kept": len(keep),
            "lightrag_before": len(present),
        }


async def insert_document(text: str, doc_id: str = "", filename: str = "", *, rebuild: bool = False) -> str:
    """Insert a document into LightRAG for knowledge graph extraction."""
    if should_skip_graph(filename):
        logger.info(f"Skipping KG extraction for tabular/numeric file: {filename or doc_id}")
        return "skipped: tabular file has no graph entities"
    async with _insert_lock:
        # Enumeration/deletion failures must stop admission: otherwise LightRAG
        # silently deduplicates against stale records and does no extraction.
        from src.db.metadata import MetadataStore

        store = MetadataStore()
        try:
            await store.init()
            docs = await store.list_documents()
        finally:
            await store.engine.dispose()
        live = {d.doc_id for d in docs if getattr(d, "doc_id", None)}
        if rebuild and doc_id not in live:
            raise RuntimeError("Document was deleted before knowledge graph rebuild")
        if doc_id:
            live.add(doc_id)
        rag = await get_lightrag()
        present = await _list_lightrag_doc_statuses(rag)
        for oid in sorted(plan_orphan_lightrag_docs(live, set(present))):
            logger.info(f"KG pre-insert: dropping orphan {oid} before {doc_id or filename}")
            if not await _delete_lightrag_doc(rag, oid):
                raise RuntimeError(f"Knowledge graph cleanup failed for {oid}; document was not submitted")
        # Reset stale status/graph anchors. Partial retries retain successful
        # extraction caches; a full rebuild of a processed document clears them.
        status = present.get(doc_id)
        if status and (rebuild or status != DocStatus.PROCESSED.value):
            previous = await rag.doc_status.get_by_id(doc_id)
            retry_partial = bool(((previous or {}).get("metadata") or {}).get(FAILURES_KEY))
            if not await _delete_lightrag_doc(rag, doc_id, clear_cache=not retry_partial):
                raise RuntimeError(f"Knowledge graph reset failed for {doc_id}")
        elif status == DocStatus.PROCESSED.value:
            return "already processed"

        try:
            result = await rag.ainsert(
                text,
                ids=[doc_id] if doc_id else None,
                file_paths=[filename] if filename else None,
            )
            # LightRAG catches per-document failures internally. A returning
            # ainsert (or a tracking ID) alone does not establish success.
            if doc_id:
                status_record = await rag.doc_status.get_by_id(doc_id)
                status = (status_record or {}).get("status")
                if status != DocStatus.PROCESSED:
                    detail = (status_record or {}).get("error_msg")
                    raise RuntimeError(
                        f"LightRAG document status is {status or 'missing'}: "
                        f"{detail or 'extraction did not finish'}"
                    )
            # Ensure GraphML is on disk for the admin UI disk fallback
            await rag.chunk_entity_relation_graph.index_done_callback()
            logger.info(f"LightRAG insert complete: {filename or doc_id}")

            # Clear cached query responses since graph data changed.
            # Keep extract/summary caches (expensive, chunk-specific, still valid).
            _invalidate_query_cache()

            return result
        except asyncio.CancelledError:
            # Timeout or task cancel — free the pipeline so the next attempt can run
            await release_pipeline_busy()
            raise
        except Exception as e:
            _invalidate_query_cache()  # Partial successful chunks may have changed the graph.
            logger.error(f"LightRAG insert failed: {e}")
            await release_pipeline_busy()
            raise


def _invalidate_query_cache():
    """Remove only 'query' entries from LightRAG's LLM cache.

    Extract and summary caches are tied to specific chunks and remain valid
    after new documents are added. Query caches contain stale answers that
    may not reflect newly ingested data.
    """
    import json
    from pathlib import Path

    cache_file = Path("data/lightrag/kv_store_llm_response_cache.json")
    if not cache_file.exists():
        return

    try:
        data = json.loads(cache_file.read_text())
        before = len(data)
        data = {k: v for k, v in data.items() if v.get("cache_type") != "query"}
        removed = before - len(data)
        if removed:
            cache_file.write_text(json.dumps(data, indent=2))
            logger.info(f"Invalidated {removed} query cache entries (kept {len(data)} extract/summary entries)")
    except Exception as e:
        logger.warning(f"Query cache invalidation failed: {e}")


async def _get_allowed_filenames(user_groups: list[str]) -> set[str] | None:
    """Get filenames the user can access based on ACL groups.
    Returns None if user has ALL access (no filtering needed).
    """
    if "ALL" in user_groups:
        return None  # no filtering

    from src.db.metadata import MetadataStore

    store = MetadataStore()
    await store.init()
    docs = await store.list_documents(user_groups)
    return {d.filename for d in docs}


def _files_to_allowed_entities(allowed_files: set[str]) -> set[str]:
    """Trace filenames through LightRAG chunks to find entity names."""
    import json as json_mod
    import re
    from pathlib import Path

    chunks_file = Path("data/lightrag/kv_store_text_chunks.json")
    if not chunks_file.exists():
        return set()

    chunk_data = json_mod.loads(chunks_file.read_text())
    allowed_chunks = {cid for cid, data in chunk_data.items()
                      if data.get("file_path", "") in allowed_files}

    graphml = Path("data/lightrag/graph_chunk_entity_relation.graphml")
    if not graphml.exists():
        return set()

    content = graphml.read_text()
    allowed_entities = set()

    for match in re.finditer(
        r'<node id="([^"]+)"[^>]*>(.*?)</node>', content, re.DOTALL
    ):
        name = match.group(1)
        source_match = re.search(r'<data key="d3">(.*?)</data>', match.group(2), re.DOTALL)
        if source_match:
            source_chunks = source_match.group(1).replace("&lt;SEP&gt;", "<SEP>").split("<SEP>")
            if any(c.strip() in allowed_chunks for c in source_chunks):
                allowed_entities.add(name)

    return allowed_entities


async def _get_acl_allowed_entities(user_groups: list[str]) -> set[str] | None:
    """Get entity names the user can see based on source document ACLs.
    Returns None if user has ALL access.
    """
    if "ALL" in user_groups:
        return None

    allowed_files = await _get_allowed_filenames(user_groups)
    if allowed_files is None:
        return None

    return _files_to_allowed_entities(allowed_files)


def _get_dataset_allowed_entities(ds_id: int) -> set[str] | None:
    """Get entity names from documents belonging to a specific dataset.
    Returns None if ds_id is 0 (no filtering).
    """
    if not ds_id:
        return None

    import asyncio
    from src.db.metadata import MetadataStore

    async def _fetch():
        store = MetadataStore()
        await store.init()
        docs = await store.list_documents()
        return {d.filename for d in docs if d.dataset_id == ds_id}

    try:
        allowed_files = asyncio.run(_fetch())
    except RuntimeError:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            allowed_files = pool.submit(asyncio.run, _fetch()).result()

    if not allowed_files:
        return set()

    return _files_to_allowed_entities(allowed_files)


async def _get_allowed_filenames_for_query(user_groups: list[str] | None, dataset_ids,
                                            allowed_doc_ids=None) -> set[str]:
    """Reject ambiguous filenames until the graph carries immutable source IDs."""
    from src.api.routes_ingest import get_metadata_store
    from src.retrieval.query_scope import in_datasets
    store = get_metadata_store()
    docs = await store.list_documents()
    off = await store.off_dataset_ids()
    allowed_ids = set(allowed_doc_ids) if allowed_doc_ids is not None else None
    allowed_files, denied_files = set(), set()
    for d in docs:
        permitted = (user_groups is not None and d.dataset_id not in off
            and ("ALL" in user_groups or set(user_groups).intersection(d.acl_groups))
            and in_datasets(d, dataset_ids)
            and (allowed_ids is None or d.doc_id in allowed_ids))
        (allowed_files if permitted else denied_files).add(d.filename)
    return allowed_files - denied_files


def _file_path_allowed(file_path: str, allowed_files: set[str] | None) -> bool:
    if allowed_files is None:
        return False
    paths = [p.strip() for p in file_path.split("<SEP>")]
    return bool(paths) and all(p and p in allowed_files for p in paths)


async def query_graph(question: str, mode: str = "hybrid", user_groups: list[str] | None = None,
                      dataset_ids=None, allowed_doc_ids=None) -> dict:
    """Return source-filtered graph data, without an extra answer-generation pass."""
    empty = {"context": "", "mode": mode}
    if not user_groups or allowed_doc_ids == []:
        return empty
    try:
        allowed_files = await _get_allowed_filenames_for_query(user_groups, dataset_ids, allowed_doc_ids)
        if not allowed_files:
            return empty
        rag = await get_lightrag()
        data = await rag.aquery_data(question, param=QueryParam(mode=mode, top_k=20))
        inner = data.get("data", {})
        # A merged description is visible only when every contributing source
        # is visible. Missing or ambiguous provenance never grants access.
        entities = [e for e in inner.get("entities", [])
                    if _file_path_allowed(e.get("file_path", ""), allowed_files)]
        chunks = [c for c in inner.get("chunks", [])
                  if _file_path_allowed(c.get("file_path", ""), allowed_files)]
        parts = []
        for e in entities:
            parts.append(f"Derived graph relationship [{e.get('file_path')}]: "
                         f"{e.get('entity_name', '')}: {e.get('description', '')}")
        for c in chunks:
            parts.append(f"Source excerpt [{c.get('file_path')}]: {c.get('content', '')}")
        return {"context": "\n".join(parts), "mode": mode,
                "retrieval_hints": [{"term": e.get('entity_name', ''),
                    "filenames": [p.strip() for p in e['file_path'].split('<SEP>')]}
                    for e in entities[:40]]}
    except Exception as e:
        logger.error(f"LightRAG query failed: {e}")
        return {**empty, "error": str(e)}


async def get_graph_data(question: str, mode: str = "local") -> dict:
    """Get raw graph data (entities, relationships) without LLM synthesis."""
    rag = await get_lightrag()
    try:
        data = await rag.aquery_data(question, param=QueryParam(mode=mode))
        return data
    except Exception as e:
        logger.error(f"LightRAG query_data failed: {e}")
        return {}


async def get_knowledge_graph(entity_name: str, max_depth: int = 3) -> dict:
    """Get a subgraph starting from an entity."""
    rag = await get_lightrag()
    try:
        kg = await rag.get_knowledge_graph(
            node_label=entity_name,
            max_depth=max_depth,
            max_nodes=100,
        )
        return kg
    except Exception as e:
        logger.error(f"LightRAG get_knowledge_graph failed: {e}")
        return {}


async def is_graph_populated() -> bool:
    """Check if the knowledge graph has any data."""
    rag = await get_lightrag()
    try:
        labels = await rag.get_graph_labels()
        return bool(labels)
    except Exception:
        return False
