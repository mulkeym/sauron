import pytest
from unittest.mock import patch, MagicMock, AsyncMock
from src.agent.graph import create_agent_graph, run_agent
from src.agent.state import QueryType
from src.retrieval.models import RetrievedChunk, ChunkMetadata, Citation

def _make_chunk(text="Test content", score=0.9):
    return RetrievedChunk(text=text, score=score, metadata=ChunkMetadata(doc_id="d1", filename="test.pdf", doc_type="pdf", chunk_index=0, start_char=0, acl_groups=["finance"]))

def searched(*chunks):
    """What the search of the documents gives to the next steps."""
    return AsyncMock(side_effect=lambda *a, **k: {
        "retrieved_chunks": list(chunks), "technical_context_keys": [], "warnings": [], "retrieval_attempts": 1, "search": {
            "files": 1, "ranked": 9, "checked": 9, "useful": len(chunks), "names": ["test.pdf"][:len(chunks)], "stopped": False, "in_notes": []}})


def test_create_agent_graph():
    mock_store = MagicMock()
    from src.db.schema_registry import SchemaRegistry
    graph = create_agent_graph(vector_store=mock_store, schema_registry=SchemaRegistry())
    assert graph is not None


def test_create_agent_graph_without_synthesize_ends_at_merge():
    g = create_agent_graph(vector_store=MagicMock(), schema_registry=MagicMock(),
                           metadata_store=MagicMock(), include_synthesize=False)
    nodes = set(g.get_graph().nodes.keys())
    assert "merge" in nodes
    assert "synthesize" not in nodes


def test_create_agent_graph_includes_synthesize_by_default():
    g = create_agent_graph(vector_store=MagicMock(), schema_registry=MagicMock(),
                           metadata_store=MagicMock())
    assert "synthesize" in set(g.get_graph().nodes.keys())

@pytest.mark.asyncio
async def test_run_agent_lookup(monkeypatch):
    from src.retrieval.query_scope import QueryScope
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope", AsyncMock(return_value=QueryScope(("d1",), "test")))
    mock_store = MagicMock()
    monkeypatch.setattr("src.agent.strategies.search.retrieve", searched(_make_chunk("Policy 4.2 says expenses over $500 need approval")))
    with patch("src.agent.classifier.generate", return_value='{"query_type": "lookup", "sub_tasks": ["Find policy 4.2"]}'):
        with patch("src.agent.synthesizer.generate", side_effect=lambda **k: "Approval for expenses over $500 " + __import__("re").search(r"\[E[0-9]+\]", k["user_prompt"])[0]):
            from src.db.schema_registry import SchemaRegistry
            result = await run_agent(question="What is policy 4.2?", user_groups=["finance"], vector_store=mock_store, schema_registry=SchemaRegistry())
    assert "approval" in result.answer.lower() or "500" in result.answer
    assert len(result.citations) >= 1

def test_merge_results_reranks_when_enabled(monkeypatch):
    from src.retrieval.vector_store import VectorStore
    from src.config import settings

    calls = {}

    def fake_rerank(chunks, text_query, top_n, boosts=None):
        calls["args"] = (text_query, top_n, boosts)
        return chunks

    vs = VectorStore.__new__(VectorStore)
    monkeypatch.setattr(vs, "rerank_chunks", fake_rerank)
    monkeypatch.setattr(settings, "rerank_final_enabled", True)
    monkeypatch.setattr(settings, "rerank_final_top_n", 7)

    from src.agent.graph import _rerank_merge
    state = {"question": "hello", "retrieved_chunks": [1, 2], "feedback_boosts": {"d1": 0.3}}
    out = _rerank_merge(state, vs)
    assert out == {}
    assert calls["args"] == ("hello", 7, {"d1": 0.3})


def test_merge_results_noop_when_disabled(monkeypatch):
    from src.agent.graph import _rerank_merge
    from src.retrieval.vector_store import VectorStore
    from src.config import settings

    vs = VectorStore.__new__(VectorStore)
    def boom(*a, **k):
        raise AssertionError("rerank should not run when disabled")
    monkeypatch.setattr(vs, "rerank_chunks", boom)
    monkeypatch.setattr(settings, "rerank_final_enabled", False)
    out = _rerank_merge({"question": "x", "retrieved_chunks": [1]}, vs)
    assert out == {}


@pytest.mark.asyncio
async def test_run_agent_no_results(monkeypatch):
    from src.retrieval.query_scope import QueryScope
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope",
                        AsyncMock(return_value=QueryScope(("d1",), "test")))
    mock_store = MagicMock()
    monkeypatch.setattr("src.agent.strategies.search.retrieve", searched())
    with patch("src.agent.classifier.generate", return_value='{"query_type": "lookup", "sub_tasks": ["search"]}'):
        from src.db.schema_registry import SchemaRegistry
        result = await run_agent(question="Something obscure", user_groups=["finance"], vector_store=mock_store, schema_registry=SchemaRegistry())
    assert "could not find" in result.answer.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("tables, rows, passages", [
    ({"sql_results": [{"x": 1}], "structured_trace": {"status": "ran"}, "retrieved_chunks": [_make_chunk("row")]}, [{"x": 1}], 1),
    ({"sql_results": [{"x": 1}], "retrieved_chunks": [_make_chunk("row", score=0.1).model_copy(update={"metadata": ChunkMetadata(
        doc_id="d2", filename="t.xlsx", doc_type="xlsx", chunk_index=0, start_char=0, acl_groups=["x"])})]}, [{"x": 1}], 2),
    ({}, None, 1)])
async def test_the_search_and_the_tables_are_put_together(monkeypatch, tables, rows, passages):
    from src.agent import graph as g
    monkeypatch.setattr("src.agent.strategies.search.retrieve", searched(_make_chunk("L")))
    monkeypatch.setattr(g, "retrieve_structured", AsyncMock(return_value={**tables, "warnings": ["Cut."]} if tables else {}))
    out = await g._search_text_and_tables({"question": "q", "user_groups": ["x"]}, None, None)
    assert out.get("sql_results") == rows and out["warnings"] == (["Cut."] if tables else [])
    assert out["retrieved_chunks"][0].text == "L" and len(out["retrieved_chunks"]) == passages


@pytest.mark.asyncio
async def test_run_agent_temporal_does_not_nameerror(monkeypatch):
    from src.retrieval.query_scope import QueryScope
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope",
                        AsyncMock(return_value=QueryScope(("d1",), "test")))
    # TEMPORAL (and the default else) branch used to reference an undefined name.
    mock_store = MagicMock()
    monkeypatch.setattr("src.agent.strategies.search.retrieve", searched(_make_chunk("Something dated 2025")))
    with patch("src.agent.classifier.generate", return_value='{"query_type": "temporal", "sub_tasks": ["when"]}'):
        with patch("src.agent.synthesizer.generate", return_value="Here is the dated info [1]."):
            from src.db.schema_registry import SchemaRegistry
            result = await run_agent(question="what changed in 2025?", user_groups=["finance"], vector_store=mock_store, schema_registry=SchemaRegistry())
    assert result.answer  # completed without NameError


@pytest.mark.asyncio
async def test_run_agent_streamed_copies_query_type():
    from src.agent.graph import run_agent_streamed
    from src.agent.state import QueryType
    from src.generation.rag_chain import RAGResponse

    class FakeGraph:
        async def astream(self, initial, stream_mode="updates"):
            yield {"classify": {"query_type": QueryType.LOOKUP, "answer": "hi", "citations": []}}

    with patch("src.agent.graph.create_agent_graph", return_value=FakeGraph()):
        out = await run_agent_streamed(
            question="q", user_groups=["finance"],
            vector_store=MagicMock(), schema_registry=MagicMock(),
        )
    assert isinstance(out, RAGResponse)
    assert out.query_type == "lookup"
