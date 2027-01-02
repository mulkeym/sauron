"""Sauron says for how many days it keeps questions. Their wording mustn't stay behind somewhere else."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.audit import activity
from src.config import settings


@pytest.mark.asyncio
async def test_the_knowledge_graph_keeps_no_questions(monkeypatch):
    from src.knowledge import graph_rag
    made = {}

    def lightrag(**values):
        made.update(values)
        return SimpleNamespace(initialize_storages=AsyncMock())
    monkeypatch.setattr(graph_rag, "LightRAG", lightrag)
    monkeypatch.setattr(graph_rag, "_detect_embed_dim", lambda: 3)
    monkeypatch.setattr(graph_rag, "_rag_instance", None)
    monkeypatch.setattr(graph_rag, "_initialized", False)
    await graph_rag._open_lightrag()
    assert made["enable_llm_cache"] is False


@pytest.mark.asyncio
async def test_questions_that_the_graph_kept_earlier_are_deleted(monkeypatch, tmp_path):
    from src.knowledge import graph_rag
    monkeypatch.setattr(graph_rag, "LIGHTRAG_DIR", tmp_path)
    cache = SimpleNamespace(delete=AsyncMock(), index_done_callback=AsyncMock())
    opened = AsyncMock(return_value=SimpleNamespace(llm_response_cache=cache))
    monkeypatch.setattr(graph_rag, "get_lightrag", opened)
    assert await graph_rag.forget_questions() == 0  # no graph yet
    file = tmp_path / "kv_store_llm_response_cache.json"
    read = {"default:extract:1": {"cache_type": "extract", "original_prompt": "text of a file"}, "default:summary:2": {"cache_type": "summary"}}
    file.write_text(json.dumps(read))
    assert await graph_rag.forget_questions() == 0
    opened.assert_not_awaited()  # Opening it takes time.
    file.write_text(json.dumps(read | {"mix:keywords:3": {"cache_type": "keywords", "original_prompt": "Who asked this?"}, "mix:query:4": {"cache_type": "query"}}))
    assert await graph_rag.forget_questions() == 2
    cache.delete.assert_awaited_once_with(["mix:keywords:3", "mix:query:4"])
    cache.index_done_callback.assert_awaited_once()


def test_saved_answers_go_when_they_are_too_old_to_be_used(monkeypatch, tmp_path):
    from src.retrieval import query_cache
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path))
    monkeypatch.setattr(settings, "query_cache_mode", "exact")
    monkeypatch.setattr(settings, "query_cache_ttl_seconds", 600)
    monkeypatch.setattr(query_cache, "_cache_table", None)
    assert query_cache.forget_old() == 0 and not list(tmp_path.iterdir()), "Nothing is made just to look"
    monkeypatch.setattr("src.retrieval.vector_store._detect_vector_size", lambda: 3)
    citation = [{"source_kind": "document"}]
    for question, age in (("An old question", 601), ("A new question", 10)):
        now = time.time()
        monkeypatch.setattr(query_cache.time, "time", lambda: now - age)
        query_cache.cache_store(question, [.1, .2, .3], "Answer", citation, ["ops"], ["a"], scope_revision="r")
        monkeypatch.setattr(query_cache.time, "time", lambda: now)
    assert query_cache.forget_old() == 1
    assert [row["query_text"] for row in query_cache._get_cache_table().to_arrow().to_pylist()] == ["A new question"]
    kept = b"".join(f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    assert b"A new question" in kept and b"An old question" not in kept, "Not in the files either"
    assert query_cache.forget_old() == 0


@pytest.mark.asyncio
async def test_the_server_sees_to_it(monkeypatch):
    from src.knowledge import graph_rag
    from src.retrieval import query_cache
    graph, saved, slept = AsyncMock(side_effect=[RuntimeError("not ready yet"), 3]), [], []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            raise asyncio.CancelledError
    monkeypatch.setattr(activity.asyncio, "sleep", sleep)
    monkeypatch.setattr(graph_rag, "forget_questions", graph)
    monkeypatch.setattr(query_cache, "forget_old", lambda: saved.append(1) or 0)
    store = AsyncMock()
    store.forget_questions.return_value = 0
    with pytest.raises(asyncio.CancelledError):
        await activity.forget_old_questions(store)
    assert graph.await_count == 2, "Once it worked, there is nothing left to delete"
    assert len(saved) == 3
