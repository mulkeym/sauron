"""Text that names more than the model can list in one reply is read in halves, and nothing of it is lost."""
import asyncio
import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
import pytest_asyncio
from lightrag import LightRAG
from lightrag.utils import Tokenizer, TruncatedResponse

from src.knowledge import graph_rag
from src.knowledge.resilient_lightrag import SMALLEST, GraphOutputLimit, ResilientLightRAG, _halves, plain_reason
from tests.test_knowledge.test_lightrag_runtime import CharacterTokenizer

NAMES = [f"Maker {n:02}" for n in range(24)]
TEXT = "\n\n".join(f"{name} was awarded a contract for part {name[-2:]}. " + "The work is done in Springfield and ends next year. " * 4 for name in NAMES)


def listed(prompt: str) -> list[str]:
    """What the text in a prompt names. The instructions around it name none of these."""
    return list(dict.fromkeys(re.findall(r"Maker \d\d", prompt)))


@pytest_asyncio.fixture
async def graph(tmp_path, monkeypatch):
    """A real LightRAG, whose model can list no more than `most` names in one reply."""
    state = SimpleNamespace(most=6, gleaning=0, asked=[], again=[])

    async def model(**kwargs):
        names = listed(kwargs["prompt"] + "".join(m["content"] for m in kwargs.get("history_messages") or [] if m["role"] == "user"))
        if kwargs.get("history_messages"):
            state.again.append(names)
            if len(names) > state.most_again:
                return TruncatedResponse("entity<|#|>Half a na")
            return "<|COMPLETE|>"
        state.asked.append(names)
        if len(names) > state.most:
            return TruncatedResponse("entity<|#|>Maker 00<|#|>Organization<|#|>Half a sen")
        return "\n".join(f"entity<|#|>{n}<|#|>Organization<|#|>{n} got a contract." for n in names) + "\n<|COMPLETE|>"

    def factory(**kwargs):
        kwargs.update(working_dir=str(tmp_path), workspace="dense-" + uuid.uuid4().hex, tokenizer=Tokenizer("test", CharacterTokenizer()),
                      entity_extract_max_gleaning=state.gleaning)
        return ResilientLightRAG(**kwargs)

    async def embed(texts, **kwargs):
        return np.tile(np.array([0.3, 0.4, 0.5], dtype=np.float32), (len(texts), 1))

    state.most_again = 99
    store = SimpleNamespace(engine=SimpleNamespace(dispose=AsyncMock()), init=AsyncMock(), list_documents=AsyncMock(return_value=[]))
    monkeypatch.setattr("src.db.metadata.MetadataStore", lambda: store)
    for name, value in (("LightRAG", factory), ("_detect_embed_dim", lambda: 3), ("_embed_func", embed), ("openai_complete_if_cache", model),
                        ("_rag_instance", None), ("_initialized", False), ("_insert_lock", asyncio.Lock()), ("_opening", asyncio.Lock()),
                        ("_invalidate_query_cache", lambda: None)):
        monkeypatch.setattr(graph_rag, name, value)
    monkeypatch.setattr(graph_rag.settings, "kg_chunk_token_size", len(TEXT) + 1)
    monkeypatch.setattr(graph_rag.settings, "kg_chunk_overlap_token_size", 0)
    yield state
    if graph_rag._rag_instance is not None:
        await graph_rag._rag_instance.finalize_storages()


async def names_in_graph() -> set[str]:
    return {n["id"] for n in await (await graph_rag.get_lightrag()).chunk_entity_relation_graph.get_all_nodes()}


@pytest.mark.parametrize("at_once", [1, 8])
@pytest.mark.asyncio
async def test_everything_a_dense_piece_names_gets_into_the_graph(graph, monkeypatch, at_once):
    monkeypatch.setattr(graph_rag.settings, "llm_concurrency", at_once)
    await asyncio.wait_for(graph_rag.insert_document(TEXT, "doc1", "awards.md"), 30)
    assert await names_in_graph() == set(NAMES)
    assert len(graph.asked[0]) == 24 and max(map(len, graph.asked[-4:])) <= 6
    rag = await graph_rag.get_lightrag()
    row = await rag.doc_status.get_by_id("doc1")
    assert row["status"] == "processed" and row["chunks_count"] == 1
    assert (await rag.text_chunks.get_by_id("doc1-chunk-000"))["content"] == TEXT.strip(), "the stored text stays whole"
    node = await rag.chunk_entity_relation_graph.get_node("Maker 23")
    assert node["source_id"] == "doc1-chunk-000"


@pytest.mark.asyncio
async def test_a_short_text_can_be_dense_too(graph):
    """Two contracts in 1,800 characters can name more than a reply takes."""
    text = "\n".join(f"{name} was awarded a contract for part {name[-2:]}." for name in NAMES)
    assert len(text) < 2000
    await graph_rag.insert_document(text, "doc1", "awards.md")
    assert await names_in_graph() == set(NAMES)


@pytest.mark.asyncio
async def test_a_second_look_that_gets_too_long_is_split_too(graph):
    graph.gleaning, graph.most, graph.most_again = 1, 99, 7
    await asyncio.wait_for(graph_rag.insert_document(TEXT, "doc1", "awards.md"), 30)
    assert await names_in_graph() == set(NAMES)
    assert len(graph.again[0]) == 24 and len(graph.again[-1]) <= 7


@pytest.mark.asyncio
async def test_deleting_the_document_leaves_none_of_its_replies_behind(graph):
    graph.gleaning, graph.most, graph.most_again = 1, 99, 7
    await asyncio.wait_for(graph_rag.insert_document(TEXT, "doc1", "awards.md"), 30)
    rag = await graph_rag.get_lightrag()
    assert any("Maker" in str(e) for e in rag.llm_response_cache._data.values())
    assert await graph_rag._delete_lightrag_doc(rag, "doc1")
    assert not [e for e in rag.llm_response_cache._data.values() if "Maker" in str(e)]


@pytest.mark.asyncio
async def test_a_model_that_never_ends_is_given_up_with_a_hint(graph):
    graph.most = 0
    with pytest.raises(RuntimeError) as failed:
        await asyncio.wait_for(graph_rag.insert_document(TEXT, "doc1", "awards.md"), 30)
    said = str(failed.value)
    assert "4,096 tokens" in said and "Longest list from one piece" in said and "Search and reading" in said
    assert "C[1/1]" not in said and "RuntimeError" not in said and "doc1-chunk" not in said
    assert len(graph.asked) <= 2 * len(TEXT) / SMALLEST, "it stops at small pieces"


def piece(text):
    return {"doc1-chunk-000": {"content": text, "full_doc_id": "doc1"}}


def bare(monkeypatch, extract):
    monkeypatch.setattr(LightRAG, "_process_extract_entities", extract)
    rag = object.__new__(ResilientLightRAG)
    rag.llm_model_max_async = 1
    return rag


@pytest.mark.asyncio
async def test_other_failures_are_not_split(monkeypatch):
    seen = []

    async def extract(self, chunks, *args, **kwargs):
        seen.append(chunks)
        raise RuntimeError("the model server refused the key")

    with pytest.raises(RuntimeError, match="refused the key"):
        await bare(monkeypatch, extract)._process_extract_entities(piece(TEXT))
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_a_half_that_fails_for_good_fails_the_piece(monkeypatch):
    """Half a piece must not count as a whole one."""
    async def extract(self, chunks, *args, **kwargs):
        (text,) = (c["content"] for c in chunks.values())
        if text == TEXT:
            raise GraphOutputLimit("too long")
        if "Maker 23" in text:
            raise RuntimeError("the model server went away")
        return [({}, {})]

    rag = bare(monkeypatch, extract)
    with pytest.raises(RuntimeError, match="went away"):
        await rag._process_extract_entities(piece(TEXT))
    assert list(rag._sauron_failures["doc1"]) == ["doc1-chunk-000"]


@pytest.mark.asyncio
async def test_a_full_disk_in_one_half_stops_everything(monkeypatch):
    async def extract(self, chunks, *args, **kwargs):
        (text,) = (c["content"] for c in chunks.values())
        if text == TEXT:
            raise GraphOutputLimit("too long")
        raise OSError("disk full") if "Maker 23" in text else RuntimeError("no reply")

    with pytest.raises(OSError, match="disk full"):
        await bare(monkeypatch, extract)._process_extract_entities(piece(TEXT))


@pytest.mark.parametrize("text, first", [
    ("One is here.\n\nTwo is here.\n\nThree is here now.", "One is here.\n\nTwo is here.\n\n"),
    ("row one of it\nrow two of it\nrow three", "row one of it\n"),
    ("One is here. Two is here too, and it is longer.", "One is here. "),
    ("just words without an end", "just words "),
    ("x" * 40, "x" * 20)])
def test_text_is_cut_where_something_ends(text, first):
    halves = _halves(text)
    assert halves[0] == first and "".join(halves) == text


@pytest.mark.asyncio
async def test_what_the_graph_lacks_is_known_until_it_is_complete(graph):
    assert await graph_rag.incomplete_documents() == {}
    graph.most = 0
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(graph_rag.insert_document(TEXT, "doc1", "awards.md"), 30)
    (lacking,) = (await graph_rag.incomplete_documents()).items()
    assert lacking[0] == "doc1" and (lacking[1]["missing"], lacking[1]["parts"]) == (1, 1)
    assert lacking[1]["reason"].startswith("The model's list about a short text")
    graph.most = 99
    await asyncio.wait_for(graph_rag.insert_document(TEXT, "doc1", "awards.md", rebuild=False), 30)
    assert await graph_rag.incomplete_documents() == {} and await names_in_graph() == set(NAMES)


@pytest.mark.parametrize("error, said", [
    ("RuntimeError: C[1/1]: doc1-chunk-000: no reply", "no reply"),
    ("TimeoutError: too late", "too late"),
    ("RuntimeError: C[1/1]: d-chunk-000: AuthenticationError: Error code: 401 - {'error': {'message': 'Invalid key.', 'type': 'x'}, 'from': 'y'}",
     "The model server refused it (401): Invalid key."),
    ("RuntimeError: C[1/1]: d-chunk-000: BadRequestError: Error code: 400 - {'error': {'message': \"It's too long\", 'type': 'x'}}",
     "The model server refused it (400): It's too long")])
def test_reasons_are_plain(error, said):
    assert plain_reason(error) == said
