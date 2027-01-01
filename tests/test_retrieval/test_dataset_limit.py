"""A question can be limited to some datasets, and then nothing of another one may show up."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agent.state import AgentState
from src.db.schema_registry import SchemaRegistry, TableSchema
from src.generation.rag_chain import RAGResponse, agent_query_streamed
from src.ingestion.tabular_store import DUCKDB_DATABASE, duckdb_table_name
from src.retrieval.query_scope import in_datasets, resolve_query_scope, scoped_schemas

pytestmark = pytest.mark.asyncio


def doc(name, dataset, **values):
    return SimpleNamespace(**{"doc_id": name, "filename": name + ".pdf", "doc_type": "pdf", "acl_groups": ["team"], "dataset_id": dataset,
                              "category": "", "content_hash": "one", "chunk_count": 1, "source_url": "", "summary": "", "metadata_tags": {},
                              "created_at": None, "uploaded_by": "", **values})


@pytest.fixture
def store():
    store = AsyncMock()
    store.docs = [doc("guide", 1), doc("prices", 2), doc("notes", 3), doc("loose", 0)]

    async def usable(groups=None):
        return [d for d in store.docs if groups is None or "ALL" in groups or set(groups) & set(d.acl_groups)]
    store.list_documents.side_effect = usable
    store.get_document.side_effect = lambda i: next((d for d in store.docs if d.doc_id == i), None)
    store.off_dataset_ids.return_value = set()
    store.list_figures.return_value = []
    store.list_categories.return_value = []
    store.list_datasets.return_value = [SimpleNamespace(id=i, name=n) for i, n in ((1, "Guides"), (2, "Prices"), (3, "Notes"))]
    return store


async def test_which_documents_are_in():
    assert in_datasets(doc("a", 1), None) and in_datasets(doc("a", 0), None)
    assert in_datasets(doc("a", 1), [1, 2]) and not in_datasets(doc("a", 3), [1, 2]) and not in_datasets(doc("a", 0), [1])
    assert not in_datasets(doc("a", 1), []), "No dataset means nothing, not everything"


async def test_a_question_uses_only_documents_of_its_datasets(store):
    assert (await resolve_query_scope(["team"], store)).doc_ids == ("guide", "loose", "notes", "prices")
    assert (await resolve_query_scope(["team"], store, dataset_ids=[1, 2])).doc_ids == ("guide", "prices")
    assert (await resolve_query_scope(["ALL"], store, dataset_ids=[1])).doc_ids == ("guide",)
    assert (await resolve_query_scope(["ALL"], store, dataset_ids=[])).doc_ids == ()
    assert (await resolve_query_scope(["strangers"], store, dataset_ids=[1])).doc_ids == (), "A limit gives no access"


async def test_saved_answers_belong_to_one_limit(store):
    async def revision(datasets):
        return (await resolve_query_scope(["team"], store, dataset_ids=datasets)).revision
    assert await revision([1, 2]) == await revision([2, 1])
    assert len({await revision(None), await revision([1]), await revision([1, 2]), await revision([])}) == 4


async def test_tables_of_outside_databases_belong_to_no_dataset():
    registry = SchemaRegistry()
    registry.register(TableSchema(database=DUCKDB_DATABASE, table=duckdb_table_name("guide", "Ports"), columns=[], acl_groups=["team"]))
    registry.register(TableSchema(database="external", table="staff", columns=[], acl_groups=["team"]))

    def tables(**state):
        return [s.table for s in scoped_schemas(registry, {"user_groups": ["team"], "allowed_doc_ids": ["guide"], **state})]
    assert "staff" in tables() and "staff" in tables(dataset_ids=None)
    assert tables(dataset_ids=[1]) == [duckdb_table_name("guide", "Ports")]
    assert "staff" not in tables(dataset_ids=[])


@pytest.mark.parametrize("dataset_ids", [[1], [], None])
async def test_the_limit_reaches_saved_answers_and_the_agent(dataset_ids):
    found = SimpleNamespace(accepted=False, query_vector=None, scope_revision="r")
    with (patch("src.generation.rag_chain.judged_cache_lookup", AsyncMock(return_value=found)) as cache,
          patch("src.agent.graph.run_agent_streamed", AsyncMock(return_value=RAGResponse(answer="a", citations=[]))) as run,
          patch("src.figures.service.answer_images", AsyncMock(return_value=[])), patch("src.retrieval.index_model.require_ready")):
        await agent_query_streamed("q", ["team"], MagicMock(), SchemaRegistry(), AsyncMock(), dataset_ids=dataset_ids)
    assert cache.call_args.kwargs["dataset_ids"] == dataset_ids
    assert run.call_args.kwargs["dataset_ids"] == dataset_ids


async def test_the_agent_looks_only_in_the_datasets(store, monkeypatch):
    from src.agent import graph
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: store)
    seen = {}

    async def scope(groups, metadata_store=None, **how):
        seen.update(how)
        return await resolve_query_scope(groups, metadata_store, **how)
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope", scope)
    result = await graph.run_agent_streamed("What files are there?", ["team"], MagicMock(), SchemaRegistry(), store, dataset_ids=[1])
    assert seen["dataset_ids"] == [1]
    assert "guide.pdf" in result.answer
    assert not any(name in result.answer for name in ("prices.pdf", "notes.pdf", "loose.pdf", "Prices", "Notes")), result.answer
    nothing = await graph.run_agent_streamed("What files are there?", ["team"], MagicMock(), SchemaRegistry(), store, dataset_ids=[])
    assert ".pdf" not in nothing.answer


async def test_the_knowledge_graph_gets_files_of_the_datasets(store, monkeypatch):
    from src.knowledge.graph_rag import _get_allowed_filenames_for_query, query_graph
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: store)
    assert await _get_allowed_filenames_for_query(["team"], [1, 3]) == {"guide.pdf", "notes.pdf"}
    assert await _get_allowed_filenames_for_query(["team"], None) == {d.filename for d in store.docs}
    store.docs.append(doc("copy", 2, filename="guide.pdf"))
    assert await _get_allowed_filenames_for_query(["team"], [1, 3]) == {"notes.pdf"}, "The name alone doesn't tell them apart"
    assert (await query_graph("q", user_groups=["team"], dataset_ids=[]))["context"] == ""


async def test_pictures_are_looked_up_in_the_datasets(store, monkeypatch):
    from src.figures import service
    asked = []

    async def figures(ids):
        asked.append(list(ids))
        return []
    store.list_figures = figures
    await service.search_chunks("topology", ["team"], MagicMock(), store, dataset_ids=[2])
    assert asked[-1] == ["prices"]


async def test_the_state_knows_it():
    assert "dataset_ids" in AgentState.__annotations__ and "dataset_id" not in AgentState.__annotations__
