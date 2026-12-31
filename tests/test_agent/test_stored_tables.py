"""Tables are stored apart from the page text. Every question finds them there too."""
import json
import re
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from src.agent import synthesizer
from src.agent.graph import create_agent_graph
from src.agent.state import QueryType, chunk_key
from src.config import settings
from src.db.metadata import MetadataStore
from src.db.schema_registry import SchemaRegistry
from src.ingestion.tabular import SheetGrid
from src.retrieval.models import ChunkMetadata, RetrievedChunk
from src.retrieval.query_scope import QueryScope
from src.retrieval.vector_store import VectorStore

FORM = [["Field", "What to enter"], ["Vault name", "The name shown to operators"],
        ["Access key", "Created in the vault's console"], ["Region", "Leave empty for on-site vaults"]]
QUESTION = "Which fields does the backup form need?"


def embed(texts, *a, **k):
    return [[0.1, 0.2, 0.3] for _ in texts]


@pytest_asyncio.fixture
async def library(tmp_path, monkeypatch):
    """Real stores with made-up tables. Only the two models are replaced."""
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    monkeypatch.setattr(settings, "tabular_duckdb_path", str(tmp_path / "tables.duckdb"))
    for place in ("src.ingestion.embedder.embed_texts", "src.ingestion.tabular_ingest.embed_texts"):
        monkeypatch.setattr(place, embed)
    monkeypatch.setattr("src.ingestion.embedder.embed_query", lambda text: [0.1, 0.2, 0.3])
    monkeypatch.setattr("src.agent.strategies.search.embed_queries", embed)
    monkeypatch.setattr("src.agent.strategies.search.get_feedback_boosts", AsyncMock(return_value={}))
    monkeypatch.setattr("src.agent.strategies.search.generate", lambda user_prompt, **k: ", ".join(re.findall(r"\[Passage (\d+)\]", user_prompt)))
    monkeypatch.setattr("src.retrieval.prf.expand_query_with_prf", AsyncMock(side_effect=lambda q, v, *a: (q, v)))
    monkeypatch.setattr("src.retrieval.dates.documents_of_date", lambda *a: None)
    monkeypatch.setattr("src.agent.graph.retrieve_structured", AsyncMock(return_value={}))
    monkeypatch.setattr("src.figures.service.image_policy", lambda *a: False)
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})

    class Library:
        store, registry = VectorStore(), SchemaRegistry()
        records = MetadataStore(database_url=f"sqlite+aiosqlite:///{tmp_path}/records.db")
        reranked = []

        async def add_table(self, *grids, doc_id="guide", page=7, about="Fields of the backup form", groups=("team",)):
            from src.ingestion.tabular_ingest import ingest_grids

            def describe(system_prompt, user_prompt, **k):
                first = re.search(r"Columns: \['(\w+)'", user_prompt)[1]
                return json.dumps({"table_description": about, "key_columns": [first], "column_descriptions": {first: "Main label"}})
            _, stored = await ingest_grids(
                [SheetGrid(f"page{p}_table1", rows, [p] * len(rows)) for p, rows in enumerate(grids, page)],
                doc_id, f"{doc_id}.pdf", "pdf", list(groups), "", self.store, self.records, schema_registry=self.registry, generate_fn=describe)
            assert len(stored) == len(grids), "the test needs tables that are stored apart"

        def add_text(self, texts, doc_id="guide"):
            self.store.upsert(texts, embed(texts), [ChunkMetadata(
                doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=i, start_char=i, page=i + 1,
                acl_groups=["team"]) for i in range(len(texts))])

        async def ask(self, question=QUESTION, query_type=QueryType.LOOKUP, parts=(), documents=("guide",)):
            async def classify(state):
                return {"query_type": query_type, "sub_tasks": [question, *parts], "technical_intent": str(query_type.value)}
            monkeypatch.setattr("src.agent.graph._classify_node_factory", lambda registry: classify)
            monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope",
                                AsyncMock(return_value=QueryScope(tuple(documents), "test")))
            graph = create_agent_graph(self.store, self.registry, self.records, include_synthesize=False)
            state = await graph.ainvoke({"question": question, "user_groups": ["team"], "skip_graph": True,
                                         "retrieved_chunks": [], "sql_results": [], "warnings": [], "retrieval_attempts": 0})
            return synthesizer.build_evidence_pack(state)
    lib = Library()
    await lib.records.init()

    def search(vector, text_query, user_groups, top_k=10, tier=None, doc_ids=None):
        """The best matches first, by the share of the question's words that a passage has."""
        words = {w for w in re.findall(r"\w+", text_query.lower()) if len(w) > 3}
        found = lib.store.search(vector=vector, user_groups=user_groups, top_k=1000, tier=tier, doc_ids=doc_ids)
        for chunk in found:
            chunk.score = len(words & set(re.findall(r"\w+", chunk.text.lower()))) / len(words)
        return sorted(found, key=lambda c: -c.score)[:top_k]
    monkeypatch.setattr(lib.store, "hybrid_search_reranked", search)
    monkeypatch.setattr(lib.store, "hybrid_search", search)
    monkeypatch.setattr(lib.store, "fit", lambda question, texts: [0.9 for _ in texts])
    monkeypatch.setattr(lib.store, "rerank_chunks", lambda chunks, *a, **k: lib.reranked.extend(chunks))
    return lib


def tables(pack):
    return [c for c in pack.citations if c.chunk_size_tier == "table_row"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [QueryType.LOOKUP, QueryType.TEMPORAL, QueryType.PROCEDURE, QueryType.TROUBLESHOOTING])
async def test_a_normal_question_gets_the_whole_table_as_source_text(library, kind):
    library.add_text(["Backups run at night."])
    await library.add_table(FORM)
    pack = await library.ask(query_type=kind)
    [table] = tables(pack)
    assert table.snippet.splitlines() == ["field | what to enter", "Vault name | The name shown to operators",
                                          "Access key | Created in the vault's console",
                                          "Region | Leave empty for on-site vaults"]
    assert (table.source_kind, table.filename, table.page) == ("document", "guide.pdf", 7)
    assert "Fields of the backup form" in pack.model_context, "a table without its subject means little"
    assert "Fields of the backup form" not in table.snippet, "a description is not the document's own wording"
    assert "Backups run at night." in pack.context


@pytest.mark.asyncio
async def test_cells_are_shown_as_the_document_writes_them(library):
    """The stored number loses the unit, and a word between numbers is not stored at all."""
    await library.add_table([["Backup tier", "Price", "Share", "Copies", "Limit"], ["Bronze", "$1,200", "20%", "3", "10"],
                             ["Silver", "$2,400", "35.5%", "5", "20"], ["Gold", "$3,600", "44.5%", "7", "30"],
                             ["Gold two", "$3,700", "45%", "8", "40"], ["Gold three", "$3,800", "46%", "9", "50"],
                             ["Platinum", "$4,800", "", "9", "unlimited"]], about="Backup prices")
    [table] = tables(await library.ask("What are the backup prices?"))
    lines = table.snippet.splitlines()
    assert lines[1] == "Bronze | $1,200 | 20% | 3 | 10"
    assert lines[2] == "Silver | $2,400 | 35.5% | 5 | 20"
    assert lines[6] == "Platinum | $4,800 |  | 9 | unlimited"


@pytest.mark.asyncio
async def test_a_table_about_something_else_stays_out(library):
    library.add_text(["Certificates expire after a year."])
    await library.add_table(FORM)
    await library.add_table([["Fan", "Speed"], ["Left", "slow"], ["Right", "fast"], ["Rear", "off"]], doc_id="fans", about="Cooling")
    assert tables(await library.ask("When do certificates expire?", documents=("guide", "fans"))) == []
    [table] = tables(await library.ask(documents=("guide", "fans")))
    assert table.doc_id == "guide"


@pytest.mark.asyncio
async def test_a_part_of_the_question_finds_its_own_table(library):
    await library.add_table(FORM)
    await library.add_table([["Fan", "Speed"], ["Left", "slow"], ["Right", "fast"], ["Rear", "off"]], doc_id="fans", about="Cooling")
    pack = await library.ask(parts=["cooling"], documents=("guide", "fans"))
    assert {t.doc_id for t in tables(pack)} == {"guide", "fans"}


@pytest.mark.asyncio
async def test_a_well_matching_table_does_not_push_out_the_page_text(library):
    texts = [f"Paragraph {i} mentions a form." for i in range(12)]
    library.add_text(texts)
    await library.add_table(FORM)
    pack = await library.ask("backup form fields name operators vault shown enter what fields backup")
    assert len(tables(pack)) == 1
    assert all(text in pack.context for text in texts)
    assert library.reranked and not any(c.metadata.chunk_size_tier == "table_row" for c in library.reranked), \
        "scores are relative to the best one, so a table among them would lower those of the page text"


@pytest.mark.asyncio
async def test_tables_the_person_may_not_see_are_never_added(library):
    await library.add_table(FORM, doc_id="payroll", groups=("finance",))
    await library.add_table(FORM, doc_id="draft")
    pack = await library.ask(documents=("guide", "payroll"))
    assert tables(pack) == []


LONG = [["Site", "Uplink", "Contact"], *[[f"site{i:03}", "fibre" if i % 2 else "copper", f"person{i:03}"] for i in range(300)]]


@pytest.mark.asyncio
async def test_a_very_long_table_gives_the_matching_rows_and_says_so(library, monkeypatch):
    monkeypatch.setattr(settings, "llm_max_context", 20_000)
    await library.add_table(LONG, about="Uplinks")
    pack = await library.ask("site041 site222")
    [table] = tables(pack)
    assert table.snippet.splitlines() == ["site | uplink | contact", "site041 | fibre | person041", "site222 | copper | person222"]
    assert table.source_locator == "2 of its 300 rows"
    assert "2 of its 300 rows" in pack.model_context
    assert pack.warnings == ["Only the 2 rows that match the question best were used from guide.pdf, table 1, "
                             "which starts on page 7. It has 300 rows."]


@pytest.mark.asyncio
async def test_no_such_note_about_a_table_that_was_queried(library, monkeypatch):
    monkeypatch.setattr(settings, "llm_max_context", 20_000)
    await library.add_table(LONG, about="Uplinks")
    monkeypatch.setattr("src.agent.graph.retrieve_structured", AsyncMock(return_value={
        "sql_results": [{"n": 150}], "structured_trace": {"sql": f'SELECT count(*) AS n FROM "{library.registry.list_all()[0].table}"'}}))
    monkeypatch.setattr(synthesizer, "_resolve_sql_source_docs", lambda trace: [])
    assert (await library.ask("site041 site222")).warnings == []


@pytest.mark.asyncio
async def test_the_source_of_a_table_can_be_opened(library):
    await library.add_table(FORM)
    [table] = tables(await library.ask())
    stored = library.store.read_citation_candidates("guide", ["team"], chunk_index=table.chunk_index,
                                                    chunk_size_tier=table.chunk_size_tier, start_char=table.start_char)
    assert table.evidence_id in [synthesizer._evidence_id(repr(chunk_key(c)), c.text) for c in stored]


@pytest.mark.asyncio
async def test_rows_are_still_used_when_the_table_cannot_be_read(library, monkeypatch):
    await library.add_table(FORM)

    def busy(**k):
        raise OSError("being written")
    monkeypatch.setattr("src.ingestion.tabular_store.connect_tabular", busy)
    pack = await library.ask()
    assert "Access key" in pack.context
    assert {t.source_kind for t in tables(pack)} == {"derived"}
    assert pack.warnings == ["The tables stored from the documents could not be read in full, so details from them may be missing."]


@pytest.mark.asyncio
async def test_sentences_about_the_rows_give_way_to_the_table(library, monkeypatch):
    """The database route brings the sentences it matched."""
    await library.add_table(FORM)
    rows = library.store.get_chunks_by_doc("guide", None, "table_row")
    monkeypatch.setattr("src.agent.graph.retrieve_structured", AsyncMock(return_value={
        "sql_results": [{"n": 3}], "structured_trace": {"sql": "SELECT 3 AS n"}, "retrieved_chunks": rows}))
    monkeypatch.setattr(synthesizer, "_resolve_sql_source_docs", lambda trace: [])
    pack = await library.ask()
    assert pack.context.count("Created in the vault's console") == 1
    assert [t.source_kind for t in tables(pack)] == ["document"]


@pytest.mark.asyncio
async def test_two_tables_with_the_same_description_are_told_apart(library):
    await library.add_table([["Port", "Use"], ["ge0", "uplink"], ["ge1", "uplink"], ["ge2", "spare"]],
                            [["Port", "Use"], ["ge0", "management"], ["ge1", "failover"], ["ge2", "failover"]], about="Ports")
    [table] = tables(await library.ask("failover management"))
    assert table.page == 8
    assert table.snippet.splitlines() == ["port | use", "ge0 | management", "ge1 | failover", "ge2 | failover"]
