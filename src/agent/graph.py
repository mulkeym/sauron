from __future__ import annotations
from dataclasses import dataclass, field
from langgraph.graph import StateGraph, END
from src.agent.state import AgentState, QueryType, accumulate, chunk_key
from src.agent.classifier import _classify_node_factory
from src.agent.synthesizer import synthesize_answer
from src.agent.strategies.lookup import retrieve_lookup
from src.agent.strategies.sweep import retrieve_sweep
from src.agent.strategies.map_reduce import retrieve_map_reduce
from src.agent.strategies.analytical import retrieve_analytical
from src.agent.strategies.structured import retrieve_structured
from src.agent.strategies.cross_reference import retrieve_cross_reference
from src.db.metadata import MetadataStore
from src.db.schema_registry import SchemaRegistry
from src.generation.rag_chain import RAGResponse
from src.retrieval.models import RetrievedChunk, ChunkMetadata
from src.retrieval.vector_store import VectorStore
from src.agent.profiles import active_snapshot, profile_for_state, retrieval_limit, structured_enabled


GRAPH_UNAVAILABLE = "The knowledge graph could not be searched, so links it holds between documents may be missing."


def _query_type_str(value) -> str:
    if value is None:
        return ""
    return str(value)


def _skip_enrich(state) -> bool:
    """True when knowledge-graph enrichment should be skipped: explicitly via
    skip_graph, or for METADATA (catalog) queries where graph context is noise."""
    from src.agent.state import QueryType
    from src.agent.synthesizer import edition_clarification
    if edition_clarification(state) or state.get("skip_graph") or state.get("diagram_discovery"):
        return True
    profile = profile_for_state(state)
    if profile and not profile.graph_enrichment:
        return True
    return state.get("query_type") == QueryType.METADATA


def _rerank_merge(state, vector_store) -> dict:
    """Final-N rerank of the consolidated chunk set (mutates chunk.score in
    place; consumers sort by score). Fail-open + flag-guarded."""
    import logging
    from src.config import settings
    if not settings.rerank_final_enabled:
        return {}
    # Scores end up relative to the best one, so a stored table would lower those of the page text.
    # Files passed on as a whole aren't put in order by them.
    chunks = [c for c in state.get("retrieved_chunks", [])
              if not getattr(c, "original", None) and not getattr(c, "whole", False)]
    if not chunks:
        return {}
    boosts = state.get("feedback_boosts", {}) or {}
    from src.agent.strategies.technical import retrieval_subject
    try:
        vector_store.rerank_chunks(
            chunks, retrieval_subject(state.get("question", "")), settings.rerank_final_top_n, boosts=boosts,
        )
    except Exception as e:
        logging.getLogger("retrieval").warning(f"Final rerank skipped: {e}")
    return {}


async def _neighbours(state, vector_store) -> list:
    """The passages right before and after those the answer will be based on, because a list
    can go on there. Documents that were read as a whole need none. They are not ranked
    with the others, and what was found stays if they can't be read."""
    import asyncio
    import logging
    from src.agent.synthesizer import _filter_relevant_chunks
    chunks = state.get("retrieved_chunks", [])
    if any(c.metadata.doc_id == "map-reduce" for c in chunks):
        return []
    try:
        return list(await asyncio.to_thread(vector_store.neighbours, _filter_relevant_chunks(chunks, state.get("question", ""))))
    except Exception:
        logging.getLogger("retrieval").exception("The passages beside those found could not be read")
        return []


async def _lookup_then_structured(retry_state, vector_store, schema_registry) -> dict:
    """LOOKUP retrieval plus a capability-aware escalation. LOOKUP never queries
    structured tables, so if no SQL was produced and a registered table is relevant
    to the question, also run the gated SQL path (retrieve_structured) and merge its
    results. The relevance gate inside retrieve_structured IS the capability check;
    it uses the original question and carries domain hints. retrieve_structured
    returns {} (no-op) when no table is relevant, so plain lookups are unchanged."""
    import asyncio
    result = await asyncio.to_thread(retrieve_lookup, retry_state, vector_store=vector_store)
    if structured_enabled(retry_state) and not result.get("sql_results"):
        struct = await retrieve_structured(retry_state, vector_store, schema_registry)
        if struct.get("sql_results"):
            result["sql_results"] = struct["sql_results"]
            result["structured_trace"] = struct.get("structured_trace")
            result.setdefault("retrieved_chunks", []).extend(struct.get("retrieved_chunks", []))
        if struct.get("warnings"):
            result["warnings"] = result.get("warnings", []) + struct["warnings"]
    return result


def create_agent_graph(vector_store: VectorStore, schema_registry: SchemaRegistry, metadata_store: MetadataStore | None = None, include_synthesize: bool = True):
    graph = StateGraph(AgentState)

    async def scope_documents(state):
        from src.retrieval.query_scope import resolve_query_scope
        answer_profile = state.get("answer_profile") or active_snapshot()
        scope = await resolve_query_scope(
            state.get("user_groups", []), metadata_store,
            dataset_id=state.get("dataset_id", 0),
            allowed_doc_ids=state.get("allowed_doc_ids"),
            mode="vector_only" if state.get("skip_graph") else "full",
            answer_profile=answer_profile, question=state.get("typed_question") or state.get("question", ""),
            conversation=state.get("conversation", []),
        )
        from src.figures.service import diagram_discovery_question
        from src.agent.strategies.metadata_catalog import FROM_CATALOG, file_list_question
        file_list = file_list_question(state.get("question", ""))
        return {"diagram_discovery": not file_list and diagram_discovery_question(state.get("question", "")),
                "allowed_doc_ids": list(scope.doc_ids), "left_out_doc_ids": list(scope.left_out),
                "answer_profile": answer_profile,
                "edition_decisions": scope.edition_decisions, "revision_missing_details": list(scope.missing_details),
                "warnings": [] if file_list in FROM_CATALOG else list(scope.warnings)}  # A list shows every edition.

    graph.add_node("scope", scope_documents)
    classify_text = _classify_node_factory(schema_registry)

    async def classify(state):
        if state.get("diagram_discovery"):
            return {"query_type": QueryType.LOOKUP, "sub_tasks": [],
                    "reason": "Direct stored-diagram discovery; no catalog SQL or answer generation needed."}
        from src.agent.strategies.metadata_catalog import FROM_CATALOG, file_list_question
        if file_list_question(state.get("question", "")) in FROM_CATALOG:
            return {"query_type": QueryType.METADATA, "sub_tasks": [],
                    "reason": "Asks which files there are; the catalog lists them without a model."}
        return await classify_text(state)

    graph.add_node("classify", classify)

    async def retrieve(state: AgentState) -> dict:
        import logging
        retrieve_logger = logging.getLogger("retrieval")
        from src.agent.synthesizer import edition_clarification
        if edition_clarification(state) or not state.get("user_groups"):
            return {"retrieved_chunks": [], "sql_results": []}
        if state.get("diagram_discovery"):
            from src.figures.service import (
                authorized_figure, best_first, every_diagram_question, every_figure_chunks, reference, search_chunks)
            if every_diagram_question(state["question"]):
                figures = await every_figure_chunks(state["user_groups"], metadata_store, state.get("allowed_doc_ids") or [])
                return {"retrieved_chunks": figures, "sql_results": [], "every_figure": True, "figure_total": len(figures)}
            stored = await metadata_store.list_figures(state.get("allowed_doc_ids") or [])
            candidates = await search_chunks(
                state["question"], state.get("user_groups", []), vector_store, metadata_store,
                top_k=10, allowed_doc_ids=state.get("allowed_doc_ids"), dataset_id=state.get("dataset_id", 0))
            figures, seen = [], set()
            for chunk in candidates:
                key = (chunk.metadata.doc_id, chunk.metadata.figure_id)
                if key in seen:
                    continue
                try:
                    doc, figure = await authorized_figure(*key, state.get("user_groups", []), metadata_store)
                    if ref := reference(doc, figure):
                        figures.append((chunk, ref))
                        seen.add(key)
                except (FileNotFoundError, ValueError, OSError):
                    continue
            figures = await best_first(state["question"], figures, vector_store)
            return {"retrieved_chunks": figures, "sql_results": [], "figure_total": len(stored)}
        query_type = state.get("query_type", QueryType.LOOKUP)
        attempts = state.get("retrieval_attempts", 0)

        # On retry, use reformulated query if available
        if attempts > 0 and state.get("reformulated_query"):
            retry_state = dict(state)
            retry_state["question"] = state["reformulated_query"]
        else:
            retry_state = state

        if query_type in (QueryType.PROCEDURE, QueryType.TROUBLESHOOTING):
            from src.agent.strategies.technical import retrieve_technical
            result = await retrieve_technical(retry_state, vector_store, str(query_type))
        elif query_type == QueryType.LOOKUP:
            result = await _lookup_then_structured(retry_state, vector_store, schema_registry)
        elif query_type == QueryType.SWEEP:
            # Run both sweep (raw chunks) and map-reduce (per-doc extraction), merge results
            import asyncio as _asyncio
            sweep_result, mr_result, struct_result = await _asyncio.gather(
                retrieve_sweep(retry_state, vector_store=vector_store),
                retrieve_map_reduce(retry_state, vector_store=vector_store, schema_registry=schema_registry),
                retrieve_structured(retry_state, vector_store=vector_store, schema_registry=schema_registry)
                if structured_enabled(retry_state) else _asyncio.sleep(0, result={}),
            )
            # Merge: map-reduce synthetic chunk + sweep raw chunks (deduplicated). A file that was
            # read to the end and has nothing on the question would only take the others' place.
            from src.agent.reading_record import without_findings
            merged_chunks = mr_result.get("retrieved_chunks", [])
            seen_keys = {chunk_key(c) for c in merged_chunks}
            reading = mr_result.get("reading") or {}
            nothing = without_findings(reading)
            for c in sweep_result.get("retrieved_chunks", []):
                key = chunk_key(c)
                if key not in seen_keys and c.metadata.doc_id not in nothing:
                    c.whole = bool(reading)
                    merged_chunks.append(c)
                    seen_keys.add(key)
            for c in struct_result.get("retrieved_chunks", []):
                key = chunk_key(c)
                if key not in seen_keys:
                    merged_chunks.append(c)
                    seen_keys.add(key)
            # Stamp map-reduce's normalized relevance onto the raw chunks so the
            # playground and citations show a meaningful score instead of the
            # 0.0 that fetched-by-doc-id chunks carry.
            doc_relevance = mr_result.get("doc_relevance", {})
            if doc_relevance:
                SYNTHETIC_IDS = {"map-reduce", "knowledge-graph", "metadata-context"}
                for c in merged_chunks:
                    did = c.metadata.doc_id
                    if did not in SYNTHETIC_IDS and did in doc_relevance:
                        c.score = doc_relevance[did]
            retrieve_logger.info(f"Sweep+MapReduce merged: {len(merged_chunks)} total chunks")
            result = {"retrieved_chunks": merged_chunks, "retrieval_attempts": retry_state.get("retrieval_attempts", 0) + 1}
            if struct_result.get("sql_results"):
                result["sql_results"] = struct_result["sql_results"]
            if struct_result.get("structured_trace"):
                result["structured_trace"] = struct_result["structured_trace"]
            if mr_result.get("feedback_boosts"):
                result["feedback_boosts"] = mr_result["feedback_boosts"]
            result["technical_context_keys"] = mr_result.get("technical_context_keys", [])
            result["read_in_full"] = mr_result.get("read_in_full", [])
            result["relevant_doc_ids"] = mr_result.get("relevant_doc_ids", [])
            result["reading"] = reading
            result["warnings"] = mr_result.get("warnings", []) + struct_result.get("warnings", [])
            # Add lightweight metadata context from documents not fully MAP'd
            try:
                from src.api.routes_ingest import get_metadata_store
                _ms = get_metadata_store()
                sweep_doc_ids = {c.metadata.doc_id for c in sweep_result.get("retrieved_chunks", [])}
                extra_doc_ids = sweep_doc_ids - set(result["read_in_full"])
                if extra_doc_ids:
                    meta_parts = []
                    for did in list(extra_doc_ids)[:20]:
                        doc_rec = await _ms.get_document(did)
                        if doc_rec and getattr(doc_rec, 'metadata_tags', None):
                            meta = doc_rec.metadata_tags
                            parts = []
                            for field in ["entities", "organizations", "amounts", "identifiers", "topics"]:
                                vals = meta.get(field, [])
                                if vals:
                                    parts.append(f"{field}: {', '.join(vals[:5])}")
                            if parts:
                                meta_parts.append(f"[{doc_rec.filename}]: {'; '.join(parts)}")
                    if meta_parts:
                        meta_chunk = RetrievedChunk(
                            text=f"Additional document metadata ({len(meta_parts)} docs not fully analyzed):\n" + "\n".join(meta_parts),
                            score=0.3,
                            metadata=ChunkMetadata(
                                doc_id="metadata-context", filename="metadata_context",
                                doc_type="metadata", chunk_index=0, start_char=0, acl_groups=["ALL"],
                            ),
                        )
                        merged_chunks.append(meta_chunk)
                        retrieve_logger.info(f"Added metadata context from {len(meta_parts)} additional documents")
            except Exception as e:
                retrieve_logger.debug(f"Metadata context enrichment skipped: {e}")
        elif query_type == QueryType.ANALYTICAL:
            result = await retrieve_analytical(retry_state, vector_store=vector_store, schema_registry=schema_registry)
        elif query_type == QueryType.METADATA:
            from src.agent.strategies.metadata_catalog import retrieve_metadata_catalog
            result = await retrieve_metadata_catalog(retry_state, metadata_store=metadata_store)
        elif query_type == QueryType.CROSS_REFERENCE:
            result = await retrieve_cross_reference(retry_state, vector_store=vector_store, schema_registry=schema_registry)
        elif query_type == QueryType.TEMPORAL:
            result = await _lookup_then_structured(retry_state, vector_store, schema_registry)
        else:
            result = await _lookup_then_structured(retry_state, vector_store, schema_registry)

        # Sub-task decomposition: run additional searches for each sub-task IN PARALLEL.
        # Skipped for METADATA: catalog answers come entirely from the catalog SQL, so
        # content vector chunks would only add noise/citations.
        sub_tasks = state.get("sub_tasks", [])
        unique_tasks = [t for t in sub_tasks if t != state["question"]] if sub_tasks else []
        if unique_tasks and query_type not in (QueryType.METADATA, QueryType.PROCEDURE, QueryType.TROUBLESHOOTING):
            from src.ingestion.embedder import embed_texts
            import asyncio

            # Embed all sub-tasks in one batch (thread-safe, no concurrent model access)
            task_vectors = await asyncio.to_thread(embed_texts, unique_tasks, "query")

            # Search in parallel (safe — LanceDB handles concurrent reads)
            sub_doc_ids = state.get("allowed_doc_ids")
            async def search_subtask(task, vector):
                return await asyncio.to_thread(
                    vector_store.hybrid_search,
                    vector=vector, text_query=task,
                    user_groups=state.get("user_groups", []),
                    top_k=retrieval_limit(state, "subtask", 10), tier="small",
                    doc_ids=sub_doc_ids,
                )

            all_subtask_results = await asyncio.gather(
                *[search_subtask(t, v) for t, v in zip(unique_tasks, task_vectors)]
            )

            existing_keys = {chunk_key(c)
                            for c in result.get("retrieved_chunks", [])}
            added = 0
            for task_chunks in all_subtask_results:
                for c in task_chunks:
                    key = chunk_key(c)
                    if key not in existing_keys:
                        result.setdefault("retrieved_chunks", []).append(c)
                        existing_keys.add(key)
                        added += 1
            if added:
                retrieve_logger.info(f"Sub-task decomposition added {added} chunks from {len(unique_tasks)} sub-tasks (parallel)")

        # Tables are stored apart from the page text, which is all that was searched so far.
        if query_type != QueryType.METADATA:
            from src.agent.strategies.technical import retrieval_question
            from src.retrieval.stored_tables import add_stored_tables
            await add_stored_tables(result, [retrieval_question(retry_state), *unique_tasks], state, vector_store, schema_registry)

        # On retry, merge new chunks with existing (don't lose previous results)
        if attempts > 0:
            existing = state.get("retrieved_chunks", [])
            new_chunks = result.get("retrieved_chunks", [])
            seen = {chunk_key(c) for c in existing}
            for c in new_chunks:
                if chunk_key(c) not in seen:
                    existing.append(c)
                    seen.add(chunk_key(c))
            result["retrieved_chunks"] = existing

        return result

    graph.add_node("retrieve", retrieve)

    # Knowledge graph query — runs in parallel with retrieve (only needs question + user_groups)
    async def enrich_with_graph(state: AgentState) -> dict:
        if _skip_enrich(state):
            return {}

        question = state.get("question", "")
        try:
            import logging
            from src.knowledge.graph_rag import query_graph, is_graph_populated

            kg_logger = logging.getLogger("knowledge_graph")

            if not await is_graph_populated():
                return {}

            user_groups = state.get("user_groups", [])
            ds_id = state.get("dataset_id", 0)
            result = await query_graph(question, mode="mix", user_groups=user_groups, dataset_id=ds_id, allowed_doc_ids=state.get("allowed_doc_ids"))
            kg_context = result.get("context", "")
            if result.get("error"):
                return {"warnings": [GRAPH_UNAVAILABLE]}

            if not kg_context or len(kg_context.strip()) < 20:
                return {}

            kg_logger.info(f"LightRAG enrichment: {len(kg_context)} chars of graph context")

            kg_chunk = RetrievedChunk(
                text=f"Knowledge Graph Context:\n{kg_context}",
                score=0.5,
                metadata=ChunkMetadata(
                    doc_id="knowledge-graph", filename="knowledge_graph",
                    doc_type="graph", chunk_index=0, start_char=0, acl_groups=["ALL"],
                ),
            )
            return {"retrieved_chunks": [kg_chunk], "graph_retrieval_hints": result.get("retrieval_hints", [])}
        except Exception as e:
            import logging
            logging.getLogger("knowledge_graph").warning(f"Graph enrichment failed: {e}")
            return {"warnings": [GRAPH_UNAVAILABLE]}

    graph.add_node("enrich", enrich_with_graph)

    # Merge node: combine retrieve + enrich results before synthesis
    async def merge_results(state: AgentState) -> dict:
        """Final-N rerank over the chunks both branches produced (mutates
        scores in place; the additive reducer means we return {})."""
        if state.get("diagram_discovery"):
            return {}
        from src.agent.strategies.graph_sources import retrieve_graph_sources
        recovered = {}
        try:
            recovered = await retrieve_graph_sources(state, vector_store, metadata_store)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Graph-guided source search unavailable; retaining initial retrieval")
        if recovered:
            from src.agent.state import _merge_chunks
            state = {**state, **recovered, "retrieved_chunks": _merge_chunks(
                state.get('retrieved_chunks', []), recovered.get('retrieved_chunks', []))}
        from src.figures.service import image_policy, search_chunks
        pictures = image_policy(state.get("question", ""), state.get("answer_profile"), state.get("query_type"))
        if state.get("file_listing") or (state.get("query_type") == QueryType.METADATA and not pictures):
            return recovered  # The catalog's rows are the answer; nothing competes for a place in it.
        from src.agent.diagram_answers import MERMAID, picture_to_draw
        drawing = {}
        if pictures or MERMAID.search(state.get("question", "")):
            try:
                if MERMAID.search(state["question"]):
                    figures, chosen = await picture_to_draw(state, vector_store, metadata_store)
                    leading = [repr(chunk_key(c)) for c in figures if chosen == (c.metadata.doc_id, c.metadata.figure_id)]
                    drawing = {"picture_to_draw": chosen, "technical_context_keys": leading + state.get("technical_context_keys", [])}
                else:
                    figures = await search_chunks(
                        state["question"], state.get("user_groups", []), vector_store, metadata_store,
                        allowed_doc_ids=state.get("allowed_doc_ids"), dataset_id=state.get("dataset_id", 0),
                    )
                combined = {**state, "retrieved_chunks": state.get("retrieved_chunks", []) + figures}
                _rerank_merge(combined, vector_store)
                return {**recovered, **drawing, "retrieved_chunks": recovered.get("retrieved_chunks", []) + figures
                        + await _neighbours(combined, vector_store)}
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Supplementary figure search failed")
                return {**recovered, "warnings": ["Diagram search was unavailable; text retrieval remains available."]}
        _rerank_merge(state, vector_store)
        return {**recovered, "retrieved_chunks": recovered.get("retrieved_chunks", []) + await _neighbours(state, vector_store)}

    graph.add_node("merge", merge_results)

    graph.set_entry_point("scope")
    graph.add_edge("scope", "classify")
    # After classify, run retrieve and enrich IN PARALLEL
    graph.add_edge("classify", "retrieve")
    graph.add_edge("classify", "enrich")
    # Both feed into merge, then synthesize
    graph.add_edge("retrieve", "merge")
    graph.add_edge("enrich", "merge")
    # The playground streams the answer separately, so it builds the graph with
    # include_synthesize=False and finishes at merge (no answer produced in-graph).
    if include_synthesize:
        graph.add_node("synthesize", synthesize_answer)
        graph.add_edge("merge", "synthesize")
        graph.add_edge("synthesize", END)
    else:
        graph.add_edge("merge", END)
    return graph.compile()


async def run_agent(question: str, user_groups: list[str], vector_store: VectorStore, schema_registry: SchemaRegistry, metadata_store: MetadataStore | None = None) -> RAGResponse:
    graph = create_agent_graph(vector_store=vector_store, schema_registry=schema_registry, metadata_store=metadata_store)
    initial_state = AgentState(
        question=question, original_question=question, user_groups=user_groups,
        query_type=None, sub_tasks=[], retrieved_chunks=[], sql_results=[],
        retrieval_attempts=0, needs_reretrieval=False, reformulated_query="",
        answer="", citations=[], warnings=[],
    )
    result = await graph.ainvoke(initial_state)
    return RAGResponse(
        answer=result.get("answer", "I could not find any relevant information."),
        citations=result.get("citations", []),
        query_type=_query_type_str(result.get("query_type")),
        warnings=result.get("warnings", []),
    )


async def run_agent_streamed(
    question: str,
    user_groups: list[str],
    vector_store: VectorStore,
    schema_registry: SchemaRegistry,
    metadata_store: MetadataStore | None = None,
    step_callback=None,
    answer_profile=None, conversation=None, typed_question: str | None = None,
    stands_alone: bool = False, chat_note: str = "", activity=None,
) -> RAGResponse:
    """Run the agent graph once, emitting step_callback(node_name) per node.

    ``activity`` is told what is happening within a step, including the draft text.

    Single-pass: the final state is accumulated from the stream itself, so the
    graph executes exactly once (unlike run_agent_with_trace).
    """
    graph = create_agent_graph(vector_store=vector_store, schema_registry=schema_registry, metadata_store=metadata_store)
    initial_state = AgentState(
        question=question, original_question=question, user_groups=user_groups,
        query_type=None, sub_tasks=[], retrieved_chunks=[], sql_results=[],
        retrieval_attempts=0, needs_reretrieval=False, reformulated_query="",
        answer="", citations=[], warnings=[],
        answer_profile=answer_profile or active_snapshot(), conversation=conversation or [],
        typed_question=typed_question, stands_alone=stands_alone, chat_note=chat_note,
    )
    # Inject a live progress reporter so nodes (e.g. classify) can emit sub-steps
    # synchronously as work happens — not just the per-node label LangGraph emits
    # after a node finishes. Forwards to the same step_callback, with optional
    # structured detail. Omitted entirely when no step_callback (sync path/tests).
    if step_callback is not None:
        initial_state["progress"] = lambda name, detail=None: step_callback(name, detail)
    if activity is not None:
        initial_state["activity"] = activity
    final_state = dict(initial_state)
    async for event in graph.astream(initial_state, stream_mode="updates"):
        for node_name, node_output in event.items():
            if isinstance(node_output, dict):
                accumulate(final_state, node_output)
            # "classify" self-reports finer sub-steps via the injected progress
            # reporter; emitting its post-node label too would duplicate
            # "classifying question" in the timeline. Other nodes keep the label.
            if step_callback is not None and node_name != "classify":
                step_callback(node_name)
    return RAGResponse(
        answer=final_state.get("answer", "I could not find any relevant information."),
        citations=final_state.get("citations", []),
        query_type=_query_type_str(final_state.get("query_type")),
        warnings=final_state.get("warnings", []),
    )


@dataclass
class AgentTrace:
    steps: list = field(default_factory=list)
    total_time: float = 0.0
    query_type: str = ""
    chunks_retrieved: int = 0
    retrieval_attempts: int = 0
    strategy_memory: dict | None = None


async def run_agent_with_trace(question: str, user_groups: list[str], vector_store: VectorStore, schema_registry: SchemaRegistry, metadata_store: MetadataStore | None = None) -> tuple[RAGResponse, AgentTrace]:
    import time
    trace = AgentTrace()
    total_start = time.time()

    graph = create_agent_graph(vector_store=vector_store, schema_registry=schema_registry, metadata_store=metadata_store)
    initial_state = AgentState(
        question=question, original_question=question, user_groups=user_groups,
        query_type=None, sub_tasks=[], retrieved_chunks=[], sql_results=[],
        retrieval_attempts=0, needs_reretrieval=False, reformulated_query="",
        answer="", citations=[], warnings=[],
    )

    # Stream through nodes to capture step timings
    step_start = time.time()
    prev_node = None
    result = dict(initial_state)
    async for event in graph.astream(initial_state, stream_mode="updates"):
        now = time.time()
        for node_name, node_output in event.items():
            if prev_node:
                trace.steps.append({"step": prev_node, "time": round(now - step_start, 2), "status": "done"})
            prev_node = node_name
            step_start = now

            if isinstance(node_output, dict):
                accumulate(result, node_output)

            # Capture metadata from node outputs
            if node_name == "classify":
                trace.query_type = str(node_output.get("query_type", ""))
                trace.strategy_memory = node_output.get("strategy_memory")
            elif node_name == "retrieve":
                trace.chunks_retrieved = len(node_output.get("retrieved_chunks", []))
            elif node_name == "evaluate":
                if node_output.get("needs_reretrieval"):
                    trace.steps.append({"step": "evaluate", "time": round(time.time() - step_start, 2), "status": "re-retrieving"})

    # Final step
    if prev_node:
        trace.steps.append({"step": prev_node, "time": round(time.time() - step_start, 2), "status": "done"})

    trace.total_time = round(time.time() - total_start, 2)
    trace.retrieval_attempts = initial_state.get("retrieval_attempts", 1)

    # Get the final state from the last event
    trace.chunks_retrieved = len(result.get("retrieved_chunks", []))
    trace.retrieval_attempts = result.get("retrieval_attempts", 1)

    response = RAGResponse(
        answer=result.get("answer", "I could not find any relevant information."),
        citations=result.get("citations", []),
        query_type=_query_type_str(result.get("query_type") or trace.query_type),
        warnings=result.get("warnings", []),
    )
    return response, trace
