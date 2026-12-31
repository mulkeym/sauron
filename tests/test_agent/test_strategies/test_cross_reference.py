"""Comparisons search for every part of the question and query the tables, side by side."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.profiles import AnswerProfile, snapshot
from src.agent.strategies import cross_reference, search, structured
from src.agent.strategies.cross_reference import retrieve_cross_reference
from src.agent.strategies.structured import LOOKUP_FAILED, StructuredLookupTrace
from src.db.schema_registry import ColumnSchema, SchemaRegistry, TableSchema

STATE = {"question": "Does our spending comply with policy 4.2?", "user_groups": ["finance"], "sub_tasks": ["Get spending data", "Find policy 4.2"]}


@pytest.fixture
def registry():
    r = SchemaRegistry()
    r.register(TableSchema(database="finance_db", table="expenses", columns=[ColumnSchema(name="amount", dtype="numeric", description="Amount in USD")],
                           description="Expense records", acl_groups=["finance"]))
    return r


@pytest.fixture
def documents(monkeypatch):
    found = AsyncMock(side_effect=lambda *a, **k: {"retrieved_chunks": ["Policy 4.2"], "warnings": ["Stopped."], "search": {}})
    monkeypatch.setattr(search, "retrieve", found)
    return found


@pytest.mark.asyncio
@pytest.mark.parametrize("trace, rows, warnings", [
    ({"status": "ran", "rows": [{"amount": 750}], "row_count": 1}, [{"amount": 750}], ["Stopped."]),
    ({"status": "skipped"}, None, ["Stopped."]), ({"status": "error"}, None, ["Stopped.", LOOKUP_FAILED])])
async def test_passages_and_rows_come_together(documents, registry, monkeypatch, trace, rows, warnings):
    monkeypatch.setattr(cross_reference, "query_tables", AsyncMock(return_value=StructuredLookupTrace(query_type="analytical", **trace)))
    store = MagicMock()
    result = await retrieve_cross_reference(STATE, store, registry)
    documents.assert_awaited_once_with(STATE, store)  # with its parts, which the search looks for on its own
    assert result["retrieved_chunks"] == ["Policy 4.2"] and result["warnings"] == warnings
    assert result.get("sql_results") == rows and result["structured_trace"]["status"] == trace["status"]


@pytest.mark.asyncio
async def test_without_tables_only_the_documents_are_searched(documents, registry, monkeypatch):
    monkeypatch.setattr(structured, "generate", MagicMock(side_effect=AssertionError("no table to ask about")))
    off = snapshot("p", 1, AnswerProfile(name="p", structured_lookup=False))
    for state, tables in ((STATE, SchemaRegistry()), ({**STATE, "user_groups": ["other"]}, registry), ({**STATE, "answer_profile": off}, registry)):
        result = await retrieve_cross_reference(state, MagicMock(), tables)
        assert result["retrieved_chunks"] == ["Policy 4.2"] and "structured_trace" not in result
