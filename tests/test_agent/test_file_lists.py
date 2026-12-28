"""A question about the files themselves is answered from the catalog: complete, and without unasked pictures."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.graph import create_agent_graph
from src.agent.state import QueryType
from src.agent.strategies import metadata_catalog as catalog
from src.retrieval.query_scope import QueryScope


def _doc(doc_id, filename, doc_type="pdf", dataset_id=1):
    return SimpleNamespace(
        doc_id=doc_id, filename=filename, doc_type=doc_type, dataset_id=dataset_id, category="", acl_groups=["team"],
        chunk_count=5, source_url="", summary="", uploaded_by="", metadata_tags={},
        created_at=datetime(2026, 5, 1, tzinfo=timezone.utc))


DOCS = [_doc("d1", "branch%20guide.pdf"), _doc("d2", "network_map.vsdx", "vsdx"), _doc("d3", "branch guide 2024.pdf")]


@pytest.mark.parametrize("question,expected", [
    ("what files are available?", "all"),
    ("What documents do you have access to?", "all"),
    ("which files can I ask about", "all"),
    ("Please list all the files", "all"),
    ("can you show me the documents?", "all"),
    ("show me a list of all available documents", "all"),
    ("how many files are there?", "all"),
    ("How many documents do we have?", "all"),
    ("what are the available files?", "all"),
    ("Tell me which documents you have access to", "all"),
    ("list of files", "all"),
    ("give me the complete list of documents, please", "all"),
    ("which PDF files do we have?", "some"),
    ("which documents are PDFs?", "some"),
    ("which files are about zero trust?", "some"),
    ("show me the files uploaded last week", "some"),
    ("what files are in the SDWAN dataset?", "some"),
    ("list the documents uploaded this week", "some"),
    ("how many PDFs do we have?", ""),
    ("show me the document", ""),
    ("what are the files about?", ""),
    ("which files do I need to configure a branch?", ""),
    ("which files are needed for the upgrade?", ""),
    ("what files changed in the last upgrade?", ""),
    ("list the 5 newest files", ""),
    ("list the files with their size", ""),
    ("which configuration files are on the hub router?", ""),
    ("what files do we have and what are they about?", ""),
    ("which files describe how to configure a branch?", ""),
    ("list the steps to replace the files", ""),
    ("which documents contain diagrams?", "pictured"),
    ("Which files have pictures in them?", "pictured"),
    ("list all files with diagrams", "pictured"),
    ("show me the documents that include any figures", "pictured"),
    ("what documents do we have with diagrams?", "pictured"),
    ("which documents contain network diagrams?", ""),
    ("which documents contain diagrams of the hub?", ""),
    ("show me the diagrams in the files", ""),
    ("explain zero trust", ""),
])
def test_questions_that_ask_for_a_list_of_files(question, expected):
    assert catalog.file_list_question(question) == expected


@pytest.fixture
def ask(monkeypatch):
    """Run the whole question flow. Every step that a file list doesn't need fails the test."""
    from src.agent import graph as graph_module, synthesizer
    from src.agent.strategies import graph_sources
    from src.figures import service
    from src.retrieval import query_scope

    async def run(question, *, sql=None, docs=DOCS, visible=("d1", "d2", "d3"), left_out=(), answer=None, missing=(), wants_pictures=False):
        store = SimpleNamespace(
            list_documents=AsyncMock(return_value=docs),
            list_datasets=AsyncMock(return_value=[SimpleNamespace(id=1, name="Branches", description="")]),
            list_categories=AsyncMock(return_value=[]),
            list_figures=AsyncMock(side_effect=lambda ids: [
                {"doc_id": d, "figure_id": f} for d, f in (("d2", "a"), ("d2", "b"), ("hidden", "c")) if d in ids]))
        monkeypatch.setattr(query_scope, "resolve_query_scope", AsyncMock(return_value=QueryScope(
            tuple(visible), "revision", {}, missing_details=tuple(missing), left_out=tuple(left_out))))
        monkeypatch.setattr(graph_module, "_classify_node_factory", lambda registry: AsyncMock(
            return_value={"query_type": QueryType.METADATA, "sub_tasks": []},
            side_effect=None if sql else AssertionError("no model needed to understand this")))
        monkeypatch.setattr(catalog, "generate_sql", MagicMock(
            return_value=sql, side_effect=None if sql else AssertionError("no query needed for all files")))
        monkeypatch.setattr(synthesizer, "generate", MagicMock(
            return_value=answer, side_effect=None if answer else AssertionError("no model needed to write a list")))
        monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
        pictures = AsyncMock(return_value=[])
        monkeypatch.setattr(service, "search_chunks", pictures)
        monkeypatch.setattr(graph_sources, "retrieve_graph_sources", AsyncMock(return_value={}))
        vectors = MagicMock()
        result = await create_agent_graph(vectors, MagicMock(), store).ainvoke(
            {"question": question, "user_groups": ["team"], "retrieved_chunks": []})
        assert pictures.await_count == (1 if wants_pictures else 0)
        if not wants_pictures:
            vectors.rerank_chunks.assert_not_called()
        for call in synthesizer.generate.call_args_list:
            assert ("supplied figure passage" in call.kwargs["system_prompt"]) == wants_pictures
        return result
    return run


@pytest.mark.asyncio
async def test_all_files_are_listed_without_a_model(ask):
    result = await ask("what files are available?")
    assert "3 files" in result["answer"]
    rows = [line for line in result["answer"].splitlines() if line.startswith("| ") and "[E" in line]
    assert [("branch guide.pdf" in r, "PDF" in r, "Branches" in r, "2026-05-01" in r) for r in rows if "2024" not in r and "guide" in r] == [(True,) * 4]
    assert len(rows) == 3 and r"network\_map.vsdx" in result["answer"]
    assert sorted(c.doc_id for c in result["citations"]) == ["d1", "d2", "d3"]
    assert all(f"[{c.evidence_id}]" in result["answer"] for c in result["citations"])
    assert not result.get("warnings")


@pytest.mark.asyncio
async def test_other_editions_are_listed_and_marked(ask):
    """Answers use one edition of a document. A list that hides the others is wrong."""
    result = await ask("list all files", visible=("d1", "d2"), left_out=("d3",), missing=("software_version",))
    marked = [line for line in result["answer"].splitlines() if "answers don't use this edition" in line]
    assert "3 files" in result["answer"] and len(marked) == 1 and "2024" in marked[0]


@pytest.mark.asyncio
async def test_only_files_in_scope_are_listed(ask):
    result = await ask("what files are available?", visible=("d2",))
    assert "1 file:" in result["answer"] and "branch guide" not in result["answer"]


@pytest.mark.asyncio
async def test_no_files_is_said_plainly(ask):
    result = await ask("what files are available?", visible=())
    assert result["answer"] == "There are no files you can use here yet." and result["citations"] == []


@pytest.mark.asyncio
async def test_a_part_of_the_files_says_how_many_there_are(ask):
    result = await ask("which PDF files do we have?", sql="SELECT filename, doc_id FROM files WHERE doc_type = 'pdf' LIMIT 100")
    assert "2 of the 3 files" in result["answer"] and "network" not in result["answer"]
    assert "summaries and keywords" not in result["answer"]


@pytest.mark.asyncio
async def test_a_search_in_summaries_says_what_it_can_miss(ask):
    result = await ask("which files are about branches?", sql="SELECT filename, doc_id FROM files WHERE filename ILIKE '%branch%' OR summary ILIKE '%branch%'")
    assert "2 of the 3 files" in result["answer"] and "summaries and keywords" in result["answer"]


@pytest.mark.asyncio
async def test_a_list_by_date_misses_nothing(ask):
    """Reading the summary is not searching in it, and "on" a day is not a subject."""
    result = await ask("list the files uploaded on 1 May", sql="SELECT filename, doc_id, summary FROM files WHERE created_at::DATE = '2026-05-01'")
    assert "All 3 files match" in result["answer"] and "summaries and keywords" not in result["answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", ["SELECT filename, doc_id FROM files WHERE created_at > '2030-01-01'", "SELECT nothing FROM files"])
async def test_when_nothing_matches_all_files_are_shown_to_check(ask, sql):
    result = await ask("list the files uploaded this week", sql=sql)
    first = result["answer"].splitlines()[0]
    assert ("No file matches" in first) == ("created_at" in sql) and "all 3 files you have access to" in first
    assert len(result["citations"]) == 3 and result["answer"].count("2026-05-01") == 3


@pytest.mark.asyncio
async def test_a_list_is_not_cut_at_a_hundred_files(ask):
    docs = [_doc(f"d{i}", f"guide {i}.pdf") for i in range(130)]
    result = await ask("list the pdf files", docs=docs, visible=[d.doc_id for d in docs],
                       sql="SELECT filename, doc_id FROM files WHERE doc_type = 'pdf' LIMIT 100;")
    assert "All 130 files" in result["answer"] and len(result["citations"]) == 130


@pytest.mark.asyncio
async def test_other_questions_about_files_are_written_without_pictures(ask):
    result = await ask("how many PDFs do we have?", sql="SELECT COUNT(*) AS n FROM files WHERE doc_type = 'pdf'",
                       answer="There are two PDF files [E1].")
    assert result["answer"].startswith("There are two PDF files")


@pytest.mark.asyncio
async def test_files_with_pictures_come_from_what_is_stored(ask):
    """The question is about the files, so it needs no model, no picture search and no attached pictures."""
    result = await ask("which documents contain diagrams?")
    assert "1 of the 3 files matches" in result["answer"] and "branch" not in result["answer"].lower().replace("branches", "")
    row = next(line for line in result["answer"].splitlines() if "map" in line)
    assert row.endswith("| 2 |") and "Pictures" in result["answer"]
    assert [c.doc_id for c in result["citations"]] == ["d2"]


@pytest.mark.asyncio
async def test_no_files_with_pictures_is_said_plainly(ask):
    result = await ask("which documents contain diagrams?", visible=("d1",))
    assert "None of your files has pictures" in result["answer"] and result["citations"] == []


@pytest.mark.asyncio
async def test_two_files_are_both(ask):
    result = await ask("list the documents about branches", visible=("d1", "d3"),
                       sql="SELECT filename, doc_id FROM files WHERE filename ILIKE '%branch%'")
    assert result["answer"].startswith("Both files match:")


@pytest.mark.asyncio
async def test_pictures_are_still_searched_when_the_question_asks_for_them(ask):
    result = await ask("how many files contain a hub diagram?", sql="SELECT COUNT(*) AS n FROM files",
                       answer="Three files [E1].", wants_pictures=True)
    assert result["answer"].startswith("Three files")


@pytest.mark.asyncio
async def test_counts_include_other_editions(ask):
    result = await ask("how many PDFs do we have?", sql="SELECT COUNT(*) AS n FROM files WHERE doc_type = 'pdf'",
                       visible=("d1", "d2"), left_out=("d3",), answer="Two [E1].")
    assert result["sql_results"] == [{"n": 2}]


@pytest.mark.asyncio
async def test_a_very_long_list_is_complete(ask):
    docs = [_doc(f"d{i}", f"guide {i:04}.pdf") for i in range(1200)]
    result = await ask("list all files", docs=docs, visible=[d.doc_id for d in docs])
    assert "1200 files" in result["answer"] and len(result["citations"]) == 1200
    assert "guide 0000.pdf" in result["answer"] and "guide 1199.pdf" in result["answer"]


def test_the_source_is_the_catalog_not_a_passage():
    from src.citations import citation_label, render_citations
    source = {"filename": "guide.pdf", "chunk_index": 0, "source_kind": "catalog", "evidence_id": "E0123456789ab"}
    assert citation_label(source) == "guide.pdf — catalog entry"
    assert render_citations("guide.pdf [E0123456789ab]", [source]) == "guide.pdf [catalog entry]"


@pytest.mark.asyncio
async def test_the_scope_names_the_editions_answers_leave_out(monkeypatch):
    from src.retrieval import editions, query_scope
    from src.api import routes_ingest
    docs = [_doc("d1", "a.pdf"), _doc("d2", "b.pdf"), SimpleNamespace(**{**vars(_doc("d3", "secret.pdf")), "acl_groups": ["other"]})]
    monkeypatch.setattr(editions, "select_editions", lambda visible, *a: editions.EditionSelection(["d1"]))
    monkeypatch.setattr(query_scope.settings, "revision_selection_enabled", True)
    monkeypatch.setattr(routes_ingest, "get_schema_registry", lambda: SimpleNamespace(list_all=lambda: []))
    scope = await query_scope.resolve_query_scope(["team"], SimpleNamespace(list_documents=AsyncMock(return_value=docs)),
                                                  question="what files are available?")
    assert scope.doc_ids == ("d1",) and scope.left_out == ("d2",)


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["what files are available?", "which files contain diagrams?"])
async def test_a_list_read_from_the_catalog_is_never_a_saved_answer(monkeypatch, question):
    from src.retrieval import query_cache, query_scope
    monkeypatch.setattr(query_cache.settings, "query_cache_mode", "exact")
    monkeypatch.setattr(query_scope, "resolve_query_scope", AsyncMock(return_value=QueryScope(("d1",), "revision")))
    embed = MagicMock(return_value=[0.1])
    monkeypatch.setattr(query_cache, "embed_query", embed)
    monkeypatch.setattr(query_cache, "cache_lookup", MagicMock(return_value={"answer": "old list", "citations": []}))
    decision = await query_cache.judged_cache_lookup(question, ["team"], metadata_store=MagicMock())
    assert decision.query_vector is None and not decision.accepted
    embed.assert_not_called()
