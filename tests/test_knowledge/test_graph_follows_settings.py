"""The knowledge graph takes over changed settings while Sauron runs. With LightRAG's real stores; only the models are made up."""
import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
import pytest_asyncio
from lightrag.utils import Tokenizer

from src.config import settings
from src.knowledge import graph_rag
from src.knowledge.resilient_lightrag import ResilientLightRAG
from src.retrieval import index_model
from tests.test_knowledge.test_lightrag_runtime import CharacterTokenizer

FOUND = ('entity<|#|>Router Alpha<|#|>Artifact<|#|>Router Alpha is an edge router.\n'
         'entity<|#|>Router Beta<|#|>Artifact<|#|>Router Beta is an edge router.\n'
         'relation<|#|>Router Alpha<|#|>Router Beta<|#|>connects<|#|>Router Alpha connects to Router Beta.\n<|COMPLETE|>')


@pytest_asyncio.fixture
async def graph(tmp_path, monkeypatch):
    """``calls`` counts the model's calls, ``most`` how many ran at once. ``hold`` stops them until it is set."""
    it = SimpleNamespace(calls=0, running=0, most=0, hold=asyncio.Event(), size=3, models=[])
    it.hold.set()
    workspace = "test-" + uuid.uuid4().hex

    def factory(**kwargs):
        return ResilientLightRAG(**kwargs | {"working_dir": str(tmp_path), "workspace": workspace, "entity_extract_max_gleaning": 0,
                                             "tokenizer": Tokenizer("test", CharacterTokenizer())})

    async def embed(texts, **kwargs):
        return np.tile(np.arange(1, it.size + 1, dtype=np.float32), (len(texts), 1))

    async def answer(*, model, **kwargs):
        it.calls, it.running, it.most = it.calls + 1, it.running + 1, max(it.most, it.running + 1)
        it.models.append(model)
        try:
            await asyncio.sleep(.02)
            await it.hold.wait()
        finally:
            it.running -= 1
        return FOUND
    for name, value in {"LightRAG": factory, "_detect_embed_dim": lambda: it.size, "_embed_func": embed, "openai_complete_if_cache": answer,
                        "_rag_instance": None, "_initialized": False, "_insert_lock": asyncio.Lock(), "_opening": asyncio.Lock(),
                        "_invalidate_query_cache": lambda: None, "_safe_concurrency": lambda number: number}.items():
        monkeypatch.setattr(graph_rag, name, value)
    it.docs = []
    store = SimpleNamespace(engine=SimpleNamespace(dispose=AsyncMock()), init=AsyncMock(), list_documents=AsyncMock(side_effect=lambda: list(it.docs)))
    monkeypatch.setattr("src.db.metadata.MetadataStore", lambda: store)
    for name, value in {"llm_concurrency": 1, "kg_chunk_token_size": 400, "kg_chunk_overlap_token_size": 0}.items():
        monkeypatch.setattr(settings, name, value)
    index_model.reset()

    async def add(doc_id, length=2000):
        it.calls = it.most = 0
        text = "".join(f"Router {n} of {doc_id} connects to the hub. " for n in range(length))[:length]
        await asyncio.wait_for(graph_rag.insert_document(text, doc_id, f"{doc_id}.txt"), 30)
        it.docs.append(SimpleNamespace(doc_id=doc_id))
    it.add = add
    yield it
    it.hold.set()
    await graph_rag.close_lightrag()


@pytest.mark.asyncio
async def test_calls_at_once_and_the_size_of_the_pieces_count_from_the_next_file(graph, monkeypatch):
    await graph.add("one")
    pieces = graph.calls
    assert pieces >= 5 and graph.most == 1
    before = await graph_rag.get_lightrag()
    monkeypatch.setattr(settings, "llm_concurrency", 4)
    await graph_rag.fit()
    await graph.add("two")
    assert graph.most > 1 and abs(graph.calls - pieces) <= 1
    monkeypatch.setattr(settings, "kg_chunk_token_size", 1000)
    monkeypatch.setattr(settings, "kg_chunk_overlap_token_size", 100)
    monkeypatch.setattr(settings, "vllm_model_name", "another-model")
    await graph_rag.fit()
    await graph.add("three")
    assert graph.calls <= pieces // 2 + 1 and graph.models[-1] == "another-model"
    monkeypatch.setattr(settings, "llm_concurrency", 1)
    await graph_rag.fit()
    await graph.add("four")
    assert graph.most == 1
    assert await graph_rag.get_lightrag() is before and set(await graph_rag.list_lightrag_doc_ids()) == {"one", "two", "three", "four"}


@pytest.mark.asyncio
async def test_a_file_that_is_being_read_is_finished_with_the_earlier_settings(graph, monkeypatch):
    await graph.add("one", 100)
    graph.hold.clear()
    reading = asyncio.create_task(graph.add("two"))
    while not graph.running:
        await asyncio.sleep(.01)
    monkeypatch.setattr(settings, "llm_concurrency", 3)
    fitting = asyncio.create_task(graph_rag.fit())
    await asyncio.sleep(.1)
    assert not fitting.done() and graph.running == 1
    graph.hold.set()
    await asyncio.gather(reading, fitting)
    assert graph.most == 1
    assert (await graph_rag.list_lightrag_doc_ids())["two"] == "processed"
    await graph.add("three")
    assert graph.most > 1


@pytest.mark.asyncio
async def test_without_a_graph_there_is_nothing_to_do(graph, monkeypatch):
    monkeypatch.setattr(settings, "llm_concurrency", 3)
    await graph_rag.fit()
    assert graph_rag._rag_instance is None  # it isn't opened for that
    await graph.add("one")
    assert graph.most > 1


@pytest.mark.asyncio
async def test_a_closed_graph_is_opened_again_with_what_it_had(graph):
    await graph.add("one")
    counts = await graph_rag.get_graph_counts()
    first = await graph_rag.get_lightrag()
    await graph_rag.close_lightrag()
    assert graph_rag._rag_instance is None
    await graph_rag.close_lightrag()  # once more does no harm
    assert await graph_rag.get_graph_counts() == counts and counts[0]
    assert await graph_rag.get_lightrag() is not first
    await graph.add("two")
    assert set(await graph_rag.list_lightrag_doc_ids()) == {"one", "two"}


@pytest.mark.asyncio
async def test_while_the_index_changes_the_graph_stays_closed(graph):
    from src.retrieval.services import NotAvailable
    await graph.add("one")
    await graph_rag.close_lightrag()
    index_model.starting()
    with pytest.raises(NotAvailable):
        await graph_rag.get_lightrag()
    index_model.reset()
    assert (await graph_rag.get_graph_counts())[0]
