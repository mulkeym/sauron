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


async def query_tables(state: AgentState, schema_registry: SchemaRegistry):
    """Answer the question with SQL. The trace says what was asked, and what came of it."""
    from src.agent.strategies.structured import (
        StructuredLookupTrace, resolve_hints_for_schemas, run_structured_lookup, select_relevant_tables)
    from src.api.routes_ingest import get_hint_store, get_metadata_store
    from src.retrieval.query_scope import scoped_schemas
    question = state["question"]
    schemas = scoped_schemas(schema_registry, state)
    if not schemas:
        return StructuredLookupTrace(query_type="analytical", gate=None, status="skipped", skip_reason="no registered tables")
    # Route the (possibly large) ACL-visible corpus down to the relevant tables
    # before SQL generation, so the value-dumping schema prompt stays within the
    # model context. Without this, a broad question over a large corpus sends
    # every table's schema and overflows.
    schemas = await asyncio.to_thread(select_relevant_tables, question, schemas)
    try:
        hints = await resolve_hints_for_schemas(schemas, get_hint_store(), get_metadata_store())
    except Exception:
        hints = None
    return await asyncio.to_thread(run_structured_lookup, question, schemas, "analytical", None, None, hints)


async def retrieve_analytical(state: AgentState, vector_store, schema_registry: SchemaRegistry) -> dict:
    from src.agent.strategies import search
    from src.agent.strategies.structured import LOOKUP_FAILED, retrieve_structured
    trace = await query_tables(state, schema_registry)

    if trace.status in ("error", "skipped"):
        # "error" = SQL failed; "skipped" = no table can answer this question.
        # Either way the structured path has no answer -> search the documents.
        result = await search.retrieve(state, vector_store)
        # Tables aren't part of the documents' passages, so add the rows that match.
        if trace.skip_reason != "no registered tables":
            result["retrieved_chunks"] = result["retrieved_chunks"] + await _matching_rows(state, vector_store)
        result["structured_trace"] = trace.to_dict()
        if trace.status == "error":
            result["warnings"] = result["warnings"] + [LOOKUP_FAILED]
        return result

    # Runnable-but-empty SQL (e.g. WHERE col_0='officer' when values are O-1..O-10)
    # is a miss, not an answer. Fall back to the structured row-narrative path so the
    # glossary-annotated table_row chunks reach the synthesizer; then search the documents.
    if trace.status == "ran" and trace.row_count == 0:
        trace.fell_back = True
        structured = await retrieve_structured(state, vector_store, schema_registry)
        if structured.get("retrieved_chunks") or structured.get("sql_results"):
            structured["structured_trace"] = trace.to_dict()
            structured["retrieval_attempts"] = state.get("retrieval_attempts", 0) + 1
            return structured
        result = await search.retrieve(state, vector_store)
        result["structured_trace"] = trace.to_dict()
        result["warnings"] = result["warnings"] + structured.get("warnings", [])
        return result

    return {
        "retrieved_chunks": [],
        "sql_results": trace.rows,
        "structured_trace": trace.to_dict(),
        "retrieval_attempts": state.get("retrieval_attempts", 0) + 1,
    }
