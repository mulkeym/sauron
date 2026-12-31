"""An answer is complete, or says what it left out."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent import classifier, synthesizer
from src.agent.strategies import structured
from src.config import settings


def table_pack(rows, monkeypatch):
    monkeypatch.setattr(synthesizer, "_resolve_sql_source_docs", lambda trace: [])
    return synthesizer.build_evidence_pack({
        "question": "list the uplink of every site", "retrieved_chunks": [], "sql_results": rows,
        "structured_trace": {"sql": "SELECT site, uplink FROM sites"}})


def test_every_row_of_a_long_table_reaches_the_model(monkeypatch):
    pack = table_pack([{"site": f"site-{i:04}", "uplink": "fibre"} for i in range(700)], monkeypatch)
    assert "site-0000" in pack.model_context and "site-0699" in pack.model_context
    assert pack.warnings == []


def test_rows_that_do_not_fit_are_counted_in_plain_words(monkeypatch):
    monkeypatch.setattr(settings, "llm_max_context", 20000)
    pack = table_pack([{"site": f"site-{i:04}", "uplink": "fibre"} for i in range(700)], monkeypatch)
    [warning] = pack.warnings
    shown = pack.model_context.count("site-0")
    assert 300 < shown < 700 and len(pack.model_context) <= 20000, "as many as fit, not half"
    assert warning.startswith(f"Only the first {shown} of the 700 table rows found fit into this answer")


def test_page_text_leaves_room_for_the_rows_of_a_table_query(monkeypatch):
    """The rows answer the question. Page text that only resembles it may not take their place."""
    from src.retrieval.models import ChunkMetadata, RetrievedChunk
    monkeypatch.setattr(settings, "llm_max_context", 20000)
    monkeypatch.setattr(synthesizer, "_resolve_sql_source_docs", lambda trace: [])
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    pages = [RetrievedChunk(text=f"page {i} ".ljust(990, "x"), score=0.9, metadata=ChunkMetadata(
        doc_id="guide", filename="guide.pdf", doc_type="pdf", chunk_index=i, start_char=0, acl_groups=["ALL"])) for i in range(30)]
    pack = synthesizer.build_evidence_pack({
        "question": "list the uplink of every site", "retrieved_chunks": pages,
        "sql_results": [{"site": f"site-{i:04}", "uplink": "fibre"} for i in range(40)],
        "structured_trace": {"sql": "SELECT site, uplink FROM sites"}})
    assert "site-0000" in pack.model_context and "site-0039" in pack.model_context
    assert len(pack.context) <= 20000 and "page 10 " in pack.context
    assert not any("table rows" in w for w in pack.warnings)
    assert any("of the 30 passages found didn't fit" in w for w in pack.warnings), "the page text that did not fit is still counted"


@pytest.mark.parametrize("sql,rows,question,told", [
    ("SELECT site FROM sites LIMIT 50", 50, "list all sites", True),
    ("SELECT site FROM sites ORDER BY site\nlimit 50;", 50, "list all sites", True),
    ("SELECT site FROM sites LIMIT 50", 49, "list all sites", False),
    ("SELECT site FROM sites LIMIT 50", 50, "list the first 50 sites", False),
    ("SELECT site FROM sites ORDER BY users DESC LIMIT 5", 5, "What are the top five sites?", False),
    ("SELECT site FROM sites ORDER BY users DESC LIMIT 1", 1, "Which site is the largest?", False),
    ("SELECT site FROM (SELECT * FROM sites LIMIT 50) WHERE users > 9", 50, "list all sites", False),
    ("SELECT site FROM sites", 50, "list all sites", False),
])
def test_a_limit_nobody_asked_for_is_told(sql, rows, question, told):
    note = structured.stopped_early(sql, [{"site": i} for i in range(rows)], question)
    assert (note == f"The table query stopped at {rows} rows, so there may be more.") == told
    assert told or note is None


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed,told", [(2, True), (3, False), (0, False)])
async def test_question_parts_that_get_no_search_are_told(monkeypatch, allowed, told):
    from src.agent.profiles import AnswerProfile, snapshot
    monkeypatch.setattr(classifier, "generate", MagicMock(return_value=json.dumps(
        {"query_type": "lookup", "sub_tasks": ["uplinks", "failover", "licences", "uplinks"]})))
    result = await classifier._classify_node_factory(MagicMock())({"question": "uplinks, failover and licences?", "user_groups": ["team"],
        "answer_profile": snapshot("test", 1, AnswerProfile(name="Test", max_subtasks=allowed))})
    assert any("The question has 3 parts" in w for w in result.get("warnings", [])) == told


def file_record(number):
    return SimpleNamespace(doc_id=f"d{number}", filename=f"guide {number}.pdf", doc_type="pdf", dataset_id=1,
                           chunk_count=5, created_at=None)


def test_a_question_the_catalog_query_cannot_answer_still_sees_every_file():
    from src.agent.strategies.metadata_catalog import _catalog_snapshot_chunk
    text = _catalog_snapshot_chunk([file_record(i) for i in range(300)]).text
    assert "guide 0.pdf" in text and "guide 299.pdf" in text and "not listed" not in text


def test_a_catalog_too_big_to_show_says_how_many_files_are_missing():
    from src.agent.strategies.metadata_catalog import _catalog_snapshot_chunk
    text = _catalog_snapshot_chunk([file_record(i) for i in range(5000)]).text
    listed = text.count("guide ")
    assert 300 < listed < 5000 and len(text) < 45000
    assert f"{5000 - listed} more documents are not listed here." in text


@pytest.mark.asyncio
async def test_a_table_answer_carries_the_note(monkeypatch):
    from src.agent.strategies import metadata_catalog as catalog
    docs = [SimpleNamespace(doc_id=f"d{i}", filename=f"guide {i}.pdf", doc_type="pdf", dataset_id=1, category="",
                            acl_groups=["team"], chunk_count=5, source_url="", summary="", uploaded_by="",
                            metadata_tags={}, created_at=None) for i in range(60)]
    store = SimpleNamespace(list_documents=AsyncMock(return_value=docs), list_categories=AsyncMock(return_value=[]),
                            list_datasets=AsyncMock(return_value=[]))
    monkeypatch.setattr(catalog, "generate_sql", lambda *a, **k: "SELECT filename, doc_id FROM files LIMIT 40")
    result = await catalog.retrieve_metadata_catalog(
        {"question": "what files do we have and what are they about?", "user_groups": ["team"]}, store)
    assert result["warnings"] == ["The table query stopped at 40 rows, so there may be more."]
