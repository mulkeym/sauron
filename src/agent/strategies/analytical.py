import asyncio
import logging

from src.agent.state import AgentState
from src.db.schema_registry import SchemaRegistry

logger = logging.getLogger(__name__)


async def _matching_rows(state: AgentState, vector_store) -> list:
    from src.agent.strategies import structured
    try:
        vector = await asyncio.to_thread(structured.embed_query, state["question"])
        return await asyncio.to_thread(
            vector_store.search, vector=vector, user_groups=state["user_groups"], top_k=20,
            tier="table_row", doc_ids=state.get("allowed_doc_ids"))
    except Exception as e:
        logger.warning(f"Table rows could not be searched: {e}")
        return []


async def retrieve_analytical(state: AgentState, vector_store, schema_registry: SchemaRegistry) -> dict:
    question = state["question"]
    user_groups = state["user_groups"]

    from src.agent.strategies.structured import run_structured_lookup, StructuredLookupTrace

    from src.retrieval.query_scope import scoped_schemas
    schemas = scoped_schemas(schema_registry, state)
    if not schemas:
        from src.agent.strategies.map_reduce import retrieve_map_reduce
        result = await retrieve_map_reduce(state, vector_store=vector_store, schema_registry=schema_registry)
        result["structured_trace"] = StructuredLookupTrace(
            query_type="analytical", gate=None, status="skipped",
            skip_reason="no registered tables").to_dict()
        return result

    # Route the (possibly large) ACL-visible corpus down to the relevant tables
    # before SQL generation, so the value-dumping schema prompt stays within the
    # model context. Without this, a broad question over a large corpus sends
    # every table's schema and overflows.
    from src.agent.strategies.structured import resolve_hints_for_schemas, select_relevant_tables
    from src.api.routes_ingest import get_hint_store, get_metadata_store
    schemas = await asyncio.to_thread(select_relevant_tables, question, schemas)
    try:
        hints = await resolve_hints_for_schemas(schemas, get_hint_store(), get_metadata_store())
    except Exception:
        hints = None
    trace = await asyncio.to_thread(run_structured_lookup, question, schemas, "analytical", None, None, hints)

    if trace.status in ("error", "skipped"):
        # "error" = SQL failed; "skipped" = no table can answer this question.
        # Either way the structured path has no answer -> fall back to map-reduce.
        from src.agent.strategies.map_reduce import retrieve_map_reduce
        result = await retrieve_map_reduce(state, vector_store=vector_store, schema_registry=schema_registry)
        # Tables aren't part of the documents' passages, so add the rows that match.
        result["retrieved_chunks"] = result.get("retrieved_chunks", []) + await _matching_rows(state, vector_store)
        result["structured_trace"] = trace.to_dict()
        if trace.status == "error":
            from src.agent.strategies.structured import LOOKUP_FAILED
            result["warnings"] = result.get("warnings", []) + [LOOKUP_FAILED]
        return result

    # Runnable-but-empty SQL (e.g. WHERE col_0='officer' when values are O-1..O-10)
    # is a miss, not an answer. Fall back to the structured row-narrative path so the
    # glossary-annotated table_row chunks reach the synthesizer; then map-reduce.
    if trace.status == "ran" and trace.row_count == 0:
        trace.fell_back = True
        from src.agent.strategies.structured import retrieve_structured
        structured = await retrieve_structured(state, vector_store, schema_registry)
        if structured.get("retrieved_chunks") or structured.get("sql_results"):
            structured["structured_trace"] = trace.to_dict()
            structured["retrieval_attempts"] = state.get("retrieval_attempts", 0) + 1
            return structured
        from src.agent.strategies.map_reduce import retrieve_map_reduce
        result = await retrieve_map_reduce(state, vector_store=vector_store, schema_registry=schema_registry)
        result["structured_trace"] = trace.to_dict()
        result["warnings"] = result.get("warnings", []) + structured.get("warnings", [])
        return result

    return {
        "retrieved_chunks": [],
        "sql_results": trace.rows,
        "structured_trace": trace.to_dict(),
        "retrieval_attempts": state.get("retrieval_attempts", 0) + 1,
    }
