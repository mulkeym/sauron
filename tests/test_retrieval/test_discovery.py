"""Broad questions consider every document, also one whose summary could not be written."""
from unittest.mock import AsyncMock

import pytest

from src.agent.strategies import map_reduce, sweep
from src.config import settings
from src.retrieval.discovery import find_documents
from src.retrieval.models import ChunkMetadata
from src.retrieval.vector_store import VectorStore

QUESTION = "what is the backup link of every site?"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    monkeypatch.setattr(settings, "embedding_dimension", 2)
    store = VectorStore()

    def add(doc_id, *tiers, group="engineering"):
        store.upsert(
            texts=[f"backup link of {doc_id}, {tier}" for tier in tiers], vectors=[[1.0, 0.1]] * len(tiers),
            metadatas=[ChunkMetadata(doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=0,
                                     start_char=0, acl_groups=[group], chunk_size_tier=tier) for tier in tiers])
    store.add = add
    return store


def found(store, **options):
    return {c.metadata.doc_id for c in find_documents(
        store, [1.0, 0.1], QUESTION, user_groups=["engineering"], top_k=50, **options)}


def test_documents_with_and_without_a_summary_are_found(store):
    store.add("north", "summary", "large", "xlarge")
    store.add("south", "large", "xlarge")
    assert found(store) == {"north", "south"}


def test_documents_are_found_when_none_has_a_summary(store):
    store.add("north", "large", "xlarge")
    store.add("south", "large", "xlarge")
    assert found(store) == {"north", "south"}


def test_documents_outside_the_users_groups_or_the_scope_stay_out(store):
    store.add("north", "summary", "xlarge")
    store.add("south", "xlarge")
    store.add("private", "xlarge", group="finance")
    assert found(store) == {"north", "south"}
    assert found(store, doc_ids=["north"]) == {"north"}


def test_many_summaries_do_not_crowd_out_a_document_without_one(store):
    for n in range(30):
        store.add(f"site{n}", "summary", *["xlarge"] * 3)
    store.add("south", "xlarge")
    assert "south" in found(store)


@pytest.mark.asyncio
async def test_broad_questions_read_a_document_without_a_summary(store, monkeypatch):
    store.add("north", "summary", "large", "xlarge")
    store.add("south", "large", "xlarge")
    for module in (map_reduce, sweep):
        monkeypatch.setattr(module, "embed_query", lambda q: [1.0, 0.1])
        monkeypatch.setattr(module, "get_feedback_boosts", AsyncMock(return_value={}))
    monkeypatch.setattr(sweep, "_extract_date_filter", lambda *a: None)
    monkeypatch.setattr("src.retrieval.prf.expand_query_with_prf", AsyncMock(return_value=(QUESTION, [1.0, 0.1])))
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: None)
    monkeypatch.setattr(map_reduce, "generate", lambda **k: "Notes")
    state = {"question": QUESTION, "user_groups": ["engineering"]}
    read = await map_reduce.retrieve_map_reduce(state, vector_store=store)
    assert sorted(read["read_in_full"]) == ["north", "south"]
    raw = await sweep.retrieve_sweep(state, vector_store=store)
    assert {c.metadata.doc_id for c in raw["retrieved_chunks"]} == {"north", "south"}
