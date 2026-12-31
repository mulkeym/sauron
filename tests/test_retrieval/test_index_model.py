"""An index only fits the embedding model that made it. After a change, its vectors are computed again."""
import asyncio
import base64
import hashlib
import json
import zlib

import numpy as np
import pytest

from src.config import settings
from src.ingestion import embedder
from src.retrieval import index_model, query_cache, services
from src.retrieval.models import ChunkMetadata
from src.retrieval.vector_store import VectorStore


def vector(model, size, text):
    seed = int.from_bytes(hashlib.sha256(f"{model}|{text}".encode()).digest()[:8], "big")
    v = np.random.default_rng(seed).normal(size=size)
    return (v / np.linalg.norm(v)).tolist()


class Model:
    """The embedding model in use. ``texts`` counts what it was given, ``fails_after`` switches it off."""
    def __init__(self):
        self.name, self.size, self.texts, self.fails_after = "old", 8, [], None

    def __call__(self, texts, mode="passage", batch_size=0):
        if self.fails_after is not None and len(self.texts) + len(texts) > self.fails_after:
            raise services.NotAvailable("off")
        self.texts += texts
        return [vector(self.name, self.size, t) for t in texts]


@pytest.fixture
def model(tmp_path, monkeypatch):
    made = Model()
    monkeypatch.setattr(embedder, "embed_texts", made)
    for name, value in {"lancedb_path": str(tmp_path / "lance"), "embedding_dimension": 0, "embedding_mode": "api",
                        "embedding_model_name": "old"}.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(index_model, "GRAPH", tmp_path / "graph")
    monkeypatch.setattr(index_model, "BATCH", 10)
    monkeypatch.setattr(query_cache, "_cache_table", None)
    index_model.reset()
    yield made
    index_model.reset()


def add(store, doc_id, count, group="engineering"):
    texts = [f"passage {n} of {doc_id}" for n in range(count)]
    store.upsert(texts, embedder.embed_texts(texts), [
        ChunkMetadata(doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=n, start_char=n, acl_groups=[group],
                      page=n + 1, section_path="A > B") for n in range(count)])


def graph_file(model, name, texts):
    """A file as LightRAG writes it."""
    index_model.GRAPH.mkdir(exist_ok=True)
    matrix = np.array([vector(model.name, model.size, t) for t in texts], np.float32).reshape(-1, model.size)
    rows = [{"__id__": f"e{i}", "__created_at__": 1, "entity_name": t, "content": t,
             "vector": base64.b64encode(zlib.compress(matrix[i].astype(np.float16).tobytes())).decode()} for i, t in enumerate(texts)]
    path = index_model.GRAPH / f"vdb_{name}.json"
    path.write_text(json.dumps({"embedding_dim": model.size, "data": rows, "matrix": base64.b64encode(matrix.tobytes()).decode()}))
    return path


@pytest.fixture
def store(model):
    store = VectorStore()
    add(store, "north", 25)
    add(store, "south", 5, group="finance")
    graph_file(model, "entities", ["router", "firewall"])
    graph_file(model, "chunks", [])
    model.texts.clear()
    return store


def change(model, monkeypatch, name="new", size=12):
    model.name, model.size = name, size
    monkeypatch.setattr(settings, "embedding_model_name", name)
    monkeypatch.setattr(settings, "embedding_dimension", 0)


def rows(store):
    store._table = None
    return sorted(store.table.search().limit(None).to_list(), key=lambda r: (r["doc_id"], r["chunk_index"]))


def test_an_index_from_the_same_model_fits_and_is_remembered(store, model, monkeypatch):
    assert index_model.fits()
    assert index_model.made_with()["model"] == "old" and settings.embedding_dimension == 8
    monkeypatch.setattr(settings, "embedding_mode", "local")
    assert index_model.fits()  # another way to the same model
    model.texts.clear()
    assert index_model.fits() and not model.texts  # the built-in model can't change by itself, so it isn't even loaded


def test_a_service_is_asked_at_every_start(store, model):
    assert index_model.fits()
    model.name = "swapped"  # under the same name in the settings, with vectors of the same size
    assert not index_model.fits()


@pytest.mark.parametrize("size", [8, 12])
def test_another_model_does_not_fit_even_with_vectors_of_the_same_size(store, model, monkeypatch, size):
    index_model.fits()
    change(model, monkeypatch, size=size)
    assert not index_model.fits()


def test_the_vectors_are_computed_again_from_the_stored_text(store, model, monkeypatch):
    before = rows(store)
    change(model, monkeypatch)
    index_model.recompute(store)
    after = rows(store)
    assert len(after) == 30 and index_model.fits() and index_model.made_with() == {
        "mode": "api", "model": "new", "passage_prefix": "", "size": 12}
    for old, new in zip(before, after):
        assert np.allclose(new.pop("vector"), vector("new", 12, new["text"]), atol=1e-6)
        old.pop("vector")
        assert old == new
    found = store.search(vector("new", 12, "passage 7 of north"), ["engineering"], top_k=1)
    assert found[0].text == "passage 7 of north"
    assert store.hybrid_search("passage", vector("new", 12, "passage 7 of north"), ["engineering"], top_k=5)
    assert "south" not in {c.metadata.doc_id for c in store.search(vector("new", 12, "x"), ["engineering"], top_k=50)}


def test_the_knowledge_graph_is_computed_again_too(store, model, monkeypatch):
    change(model, monkeypatch)
    index_model.recompute(store)
    data = json.loads((index_model.GRAPH / "vdb_entities.json").read_text())
    matrix = np.frombuffer(base64.b64decode(data["matrix"]), np.float32).reshape(-1, data["embedding_dim"])
    assert data["embedding_dim"] == 12 and np.allclose(matrix[1], vector("new", 12, "firewall"), atol=1e-6)
    small = np.frombuffer(zlib.decompress(base64.b64decode(data["data"][1]["vector"])), np.float16)
    assert np.allclose(small, matrix[1], atol=1e-3) and data["data"][1]["entity_name"] == "firewall"
    assert json.loads((index_model.GRAPH / "vdb_chunks.json").read_text())["embedding_dim"] == 12


def test_a_graph_file_that_was_missed_is_noticed(store, model, monkeypatch):
    change(model, monkeypatch)
    index_model.recompute(store)
    model.name, model.size = "old", 8
    graph_file(model, "relationships", ["router to firewall"])
    model.name, model.size = "new", 12
    index_model.record_path().unlink()
    assert not index_model.fits()


def test_the_earlier_index_stays_if_the_model_stops_and_the_work_goes_on_from_there(store, model, monkeypatch):
    change(model, monkeypatch)
    model.fails_after = 15
    with pytest.raises(services.NotAvailable):
        index_model.recompute(store)
    assert len(rows(store)[0]["vector"]) == 8
    done = index_model.progress()["done"]
    assert done == 10
    model.fails_after = None
    model.texts.clear()
    index_model.recompute(store)
    assert len([t for t in model.texts if t.startswith("passage")]) == 20 and index_model.fits()


def test_going_back_to_the_earlier_model_needs_no_work(store, model, monkeypatch):
    change(model, monkeypatch)
    model.fails_after = 15
    with pytest.raises(services.NotAvailable):
        index_model.recompute(store)
    model.fails_after = None
    change(model, monkeypatch, "old", 8)
    assert index_model.fits() and not index_model._attempt().exists()


def test_an_interrupted_attempt_with_a_third_model_is_not_mixed_in(store, model, monkeypatch):
    change(model, monkeypatch)
    model.fails_after = 15
    with pytest.raises(services.NotAvailable):
        index_model.recompute(store)
    model.fails_after = None
    change(model, monkeypatch, "third", 12)
    index_model.recompute(store)
    assert index_model.fits()
    assert all(np.allclose(r["vector"], vector("third", 12, r["text"]), atol=1e-6) for r in rows(store))


def test_passages_deleted_or_closed_off_meanwhile_stay_so(store, model, monkeypatch):
    change(model, monkeypatch)
    model.fails_after = 25
    with pytest.raises(services.NotAvailable):
        index_model.recompute(store)
    model.fails_after = None
    store.delete_by_doc_id("south")
    store.synchronize_document_acl("north", ["finance"])
    index_model.recompute(store)
    assert {r["doc_id"] for r in rows(store)} == {"north"} and rows(store)[0]["acl_groups"] == ["finance"]


def test_saved_answers_of_the_earlier_model_are_dropped(store, model, monkeypatch):
    monkeypatch.setattr(settings, "embedding_dimension", 8)
    query_cache._get_cache_table()
    change(model, monkeypatch)
    index_model.recompute(store)
    assert "query_cache" not in store.db.table_names() and query_cache._cache_table is None


def test_an_empty_index_is_made_for_the_new_model(model, monkeypatch):
    monkeypatch.setattr(settings, "embedding_dimension", 8)
    store = VectorStore()
    assert store.table.count_rows() == 0
    change(model, monkeypatch)
    index_model.recompute(store)
    index_model.reset()
    add(store, "north", 2)
    assert index_model.fits() and len(rows(store)[0]["vector"]) == 12


def test_no_index_at_all_fits(model):
    assert index_model.fits()


@pytest.mark.asyncio
async def test_questions_and_uploads_wait_until_the_index_is_ready(store, model, monkeypatch):
    from unittest.mock import AsyncMock
    change(model, monkeypatch)
    monkeypatch.setattr(index_model, "RETRY", 0.01)
    monkeypatch.setattr(index_model, "_learned_questions", AsyncMock())
    monkeypatch.setattr(index_model, "_documents", AsyncMock(side_effect=[{"north", "south"}, {"north"}]))
    index_model.starting()
    model.fails_after = 15
    opened = AsyncMock()
    preparing = asyncio.create_task(index_model.prepare(store, None, opened))
    waiting = asyncio.create_task(index_model.until_ready())
    for _ in range(300):
        await asyncio.sleep(0.01)
        if index_model.progress()["error"]:
            break
    with pytest.raises(services.NotAvailable, match="10 of 30"):
        index_model.require_ready()
    with pytest.raises(services.NotAvailable):
        store.upsert(["x"], [[0.0] * 8], [ChunkMetadata(doc_id="x", filename="x", doc_type="pdf", chunk_index=0, start_char=0, acl_groups=[])])
    assert not waiting.done() and not opened.await_count
    model.fails_after = None
    await asyncio.wait_for(asyncio.gather(preparing, waiting), 10)
    index_model.require_ready()
    assert opened.await_count == 1 and index_model.progress()["state"] == index_model.READY
    assert {r["doc_id"] for r in rows(store)} == {"north"}  # the other one was deleted meanwhile


@pytest.mark.asyncio
async def test_what_was_learned_from_questions_is_kept(model, monkeypatch, tmp_path):
    from src.db.metadata import MetadataStore
    from src.retrieval import feedback
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/m.db")
    await store.init()
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: store)
    await feedback.log_feedback("which router?", vector("old", 8, "which router?"), "lookup", ["engineering"], ["north"], [], [])
    change(model, monkeypatch)
    await index_model._learned_questions(store)
    from sqlalchemy import select
    from src.db.models import QueryFeedback
    async with store.session_factory() as session:
        blobs = (await session.execute(select(QueryFeedback.query_vector_blob))).scalars().all()
    assert blobs and all(np.allclose(np.frombuffer(b, np.float32), vector("new", 12, "which router?"), atol=1e-6) for b in blobs)
