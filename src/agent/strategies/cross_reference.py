"""Questions that compare several things: every one of them is searched for, and the tables are queried."""
import asyncio

from src.agent.profiles import structured_enabled
from src.agent.state import AgentState
from src.agent.strategies import search
from src.agent.strategies.analytical import query_tables
from src.db.schema_registry import SchemaRegistry
from src.retrieval.query_scope import scoped_schemas
from src.retrieval.vector_store import VectorStore


async def _nothing():
    return None


async def retrieve_cross_reference(state: AgentState, vector_store: VectorStore, schema_registry: SchemaRegistry) -> dict:
    tables = structured_enabled(state) and scoped_schemas(schema_registry, state)
    result, trace = await asyncio.gather(
        search.retrieve(state, vector_store), query_tables(state, schema_registry) if tables else _nothing())
    if trace:
        result["structured_trace"] = trace.to_dict()
        if trace.status == "ran":
            result["sql_results"] = trace.rows
        elif trace.status == "error":
            from src.agent.strategies.structured import LOOKUP_FAILED
            result["warnings"] = result["warnings"] + [LOOKUP_FAILED]
    return result
