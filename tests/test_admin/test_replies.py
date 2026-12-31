"""What the control panel answers after a click, with a real database.

Names come from files, websites and people. They have to be shown as text: a name with
HTML in it must never become a part of the page.
"""
import asyncio
import html
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.admin import routes
from src.db.models import QueryFeedback, StrategyMemory
from tests.test_admin.test_overview import panel, seen, smuggled_pictures  # noqa: F401  (a fixture)

HOSTILE = '<img src=x onerror="alert(1)">'
SHOWN = html.escape(HOSTILE, quote=False).split('"')[0]  # up to the quote, which can be written in two ways


def is_text(answer, times=1):
    assert answer.status_code == 200, answer.text
    assert not smuggled_pictures(answer.text)
    assert answer.text.count(SHOWN) >= times, answer.text


def make(panel, what, **about):
    return asyncio.run(getattr(panel.store, what)(**about))


@pytest.fixture
def no_reading(monkeypatch):
    monkeypatch.setattr(routes, "_recategorize_uncategorized", AsyncMock(return_value=2))
    monkeypatch.setattr(routes, "get_vector_store", lambda: None)


def test_a_new_category_appears_in_the_list_at_once(panel, no_reading):
    answer = panel.post("/admin/api/categories/add", data={"name": "guides", "description": HOSTILE, "acl_groups": "engineers, ops"})
    is_text(answer)
    assert 'id="categories"' in answer.text and "hx-swap-oob" in answer.text
    assert "engineers, ops" in seen(answer.text) and "2 documents" in seen(answer.text)
    assert "already" in panel.post("/admin/api/categories/add", data={"name": "guides"}).text
    assert "status-err" in panel.post("/admin/api/categories/add", data={"name": " "}).text


def test_a_category_can_be_edited_and_the_change_dropped(panel):
    make(panel, "add_category", name="site plans", description=HOSTILE, acl_groups=["engineers"], routing_keywords=["site"])
    row = panel.get("/admin/api/categories/site%20plans/row")
    is_text(row)
    assert "/admin/api/categories/site%20plans/edit" in row.text
    form = panel.get("/admin/api/categories/site%20plans/edit")
    assert not smuggled_pictures(form.text) and 'hx-post="/admin/api/categories/site%20plans/update"' in form.text
    saved = panel.post("/admin/api/categories/site%20plans/update", data={"description": "Plans", "acl_groups": "ops", "routing_keywords": "a, b"})
    assert "Plans" in seen(saved.text) and "ops" in seen(saved.text) and "a, b" in seen(saved.text)
    assert panel.get("/admin/api/categories/missing/row").status_code == 404
    is_text(panel.get("/admin/categories"), times=0)


def test_deciding_on_a_proposed_category(panel, no_reading):
    one = make(panel, "add_proposal", proposed_name=HOSTILE, proposed_description="", proposed_acl_groups=[], proposed_keywords=[], proposed_by="Sauron")
    is_text(panel.get("/admin/proposals"))
    answer = panel.post(f"/admin/api/proposals/{one.id}/approve")
    assert "Accepted" in answer.text and "2 documents" in answer.text
    assert "Rejected" in panel.post(f"/admin/api/proposals/{one.id}/reject").text


def test_connectors_show_what_was_saved(panel):
    fields = {"name": HOSTILE, "base_url": "https://docs.example.com/", "additional_urls": "https://docs.example.com/a\nhttps://docs.example.com/b"}
    answer = panel.post("/admin/api/connectors/create", data=fields)
    is_text(answer, times=2)  # in the message and in the list
    assert answer.headers["HX-Retarget"] == "#connectors" and answer.headers["HX-Reswap"] == "outerHTML"
    connector = asyncio.run(panel.store.list_web_connectors(active_only=False))[0]
    assert connector.additional_urls == ["https://docs.example.com/a", "https://docs.example.com/b"]
    saved = panel.post(f"/admin/api/connectors/{connector.id}/update", data=fields | {"name": "Release notes"})
    assert "Release notes" in saved.text and saved.headers["HX-Retarget"] == "#connectors"
    refused = panel.post("/admin/api/connectors/create", data={"name": ""})
    assert "status-err" in refused.text and "HX-Retarget" not in refused.headers


def test_the_queue_shows_websites_and_files(panel, monkeypatch):
    from src.ingestion.queue import IngestJob, IngestStep
    now = time.time()
    jobs = [IngestJob("1", HOSTILE, "", [], "dana", step=IngestStep.PARSING, progress="Page 3 of 9", created_at=now - 70),
            IngestJob("2", "b.pdf", "", [], "sam", step=IngestStep.FAILED, error=HOSTILE),
            IngestJob("3", "c.pdf", "", [], "sam", step=IngestStep.COMPLETE, created_at=now - 30, completed_at=now, chunk_count=12, entity_count=4, relationship_count=3)]
    monkeypatch.setattr(routes.ingest_queue, "list_jobs", lambda: jobs)
    monkeypatch.setattr(routes, "_active_crawls", {
        1: {"name": HOSTILE, "status": "crawling", "pages_found": 5, "pages_ingested": 2, "started_at": now - 9, "current_url": "https://docs.example.com/x"},
        2: {"name": "Old", "status": "complete", "pages_found": 1, "pages_ingested": 1, "started_at": now - 900}})
    for path in ("/admin/queue", "/admin/api/queue/status"):
        answer = panel.get(path)
        is_text(answer, times=3)
        text = seen(answer.text)
        assert "Page 3 of 9" in text and "https://docs.example.com/x" in text and "4 and 3" in text and "Failed" in text
        assert "parsing" not in text and "Old" not in text  # plain words; finished websites leave the list


def test_uploaded_files_are_named_and_lead_to_the_queue(panel, monkeypatch, tmp_path):
    monkeypatch.setattr(routes.ingest_queue, "start_worker", AsyncMock())
    monkeypatch.setattr(routes.ingest_queue, "submit", AsyncMock(return_value="job"))
    monkeypatch.setattr(routes, "get_vector_store", lambda: None)
    kept = tmp_path / "kept"
    kept.write_text("x")
    monkeypatch.setattr(routes, "save_upload", AsyncMock(return_value=kept))
    answer = panel.post("/admin/api/documents/upload", files=[("files", ("a & b.txt", b"x")), ("files", ("c.txt", b"x"))])
    assert "a &amp; b.txt" in answer.text and "2 files" in answer.text and '/admin/queue"' in answer.text


def test_names_that_may_mean_the_same_wait_for_a_decision(panel, monkeypatch):
    from src.knowledge import graph_rag
    monkeypatch.setattr(graph_rag, "load_graph_for_ui", AsyncMock(return_value=([{"name": "</script>" + HOSTILE, "type": "device"}], [])))
    make(panel, "add_merge_proposal", entity_a_id=1, entity_a_name=HOSTILE, entity_b_id=2, entity_b_name="Branch router", confidence=.8, reason="Short form")
    page = panel.get("/admin/knowledge-graph")
    is_text(page, times=2)
    assert "Branch router" in page.text and "Short form" in page.text and page.text.count("</script>") == page.text.count("<script")
    one = asyncio.run(panel.store.list_merge_proposals())[0]
    assert "Joined" in panel.post(f"/admin/api/knowledge-graph/merge/{one.id}/approve").text
    assert "Branch router" not in panel.get("/admin/knowledge-graph").text
    make(panel, "add_merge_proposal", entity_a_id=1, entity_a_name="A", entity_b_id=2, entity_b_name="B", confidence=.8, reason="")
    other = asyncio.run(panel.store.list_merge_proposals())[0]
    assert "Left apart" in panel.post(f"/admin/api/knowledge-graph/merge/{other.id}/reject").text


@pytest.mark.parametrize("state, words", [
    ({}, "Not running"),
    ({"running": True, "total_pairs": 200, "scanned": 40, "skipped": 10, "current_pair": HOSTILE + " vs B"}, "25%"),
    ({"done": True, "auto_merged": 3, "proposed": 1, "scanned": 9}, "Finished"),
    ({"done": True, "stop_requested": True}, "Stopped"),
])
def test_looking_for_the_same_names(panel, monkeypatch, state, words):
    from src.knowledge import reconciler
    status = reconciler.ReconciliationStatus()
    vars(status).update(state)
    monkeypatch.setattr(reconciler, "_status", status)
    answer = panel.get("/admin/api/settings/reconcile-status")
    assert words in seen(answer.text) and not smuggled_pictures(answer.text)
    assert ("every 2s" in answer.text) == bool(state.get("running"))  # it asks again only while there is something to wait for


def test_what_was_learned_from_questions(panel):
    assert "Nothing yet" in panel.get("/admin/api/settings/query-metrics").text

    async def save():
        async with panel.store.session_factory() as session:
            session.add_all([
                QueryFeedback(query_text="q", query_hash="q1", doc_id="d1", was_in_map_reduce=True, was_cited=True),
                QueryFeedback(query_text="q", query_hash="q1", doc_id="d2", was_in_map_reduce=False, was_cited=False),
                StrategyMemory(query_pattern="p1", query_type="lookup", strategy_used="lookup"),
                StrategyMemory(query_pattern="p2", query_type=HOSTILE, strategy_used="x")])
            await session.commit()
    asyncio.run(save())
    answer = panel.get("/admin/api/settings/query-metrics")
    is_text(answer)
    assert "2 documents in 1 question" in seen(answer.text)
    forgotten = panel.post("/admin/api/settings/purge-feedback")
    assert "Forgotten" in forgotten.text and forgotten.headers["HX-Trigger"] == "forgotten"  # the page then asks again what is known
    assert "Nothing yet" in panel.get("/admin/api/settings/query-metrics").text


def test_model_lists_keep_the_choice_and_show_errors(panel, monkeypatch):
    import requests
    listed = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": [{"id": "small"}, {"id": HOSTILE}]})
    monkeypatch.setattr(requests, "get", lambda *a, **k: listed)
    models = panel.post("/admin/api/settings/list-llm-models", data={"vllm_base_url": "http://m", "vllm_model_name": "small"})
    is_text(models)
    assert '<option value="small" selected>' in models.text
    embedding = panel.post("/admin/api/settings/list-embedding-models", data={"embedding_api_url": "http://m", "embedding_model_name": "small"})
    is_text(embedding)
    assert '<option value="small" selected>' in embedding.text

    def refuse(*a, **k):
        raise ConnectionError(HOSTILE)
    monkeypatch.setattr(requests, "get", refuse)
    for path, field, now in (("list-llm-models", "vllm_model_name", "small"), ("list-embedding-models", "embedding_model_name", "other")):
        failed = panel.post(f"/admin/api/settings/{path}", data={field: now})
        is_text(failed)
        assert f'name="{field}"' in failed.text and f'value="{now}"' in failed.text  # a failure must not empty the setting
    monkeypatch.setattr(requests, "post", refuse)
    is_text(panel.post("/admin/api/settings/test-embedding", data={"embedding_mode": "api", "embedding_api_url": "http://m"}))


def test_backups(panel, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert "No backups yet" in panel.get("/admin/api/backup/list").text
    (tmp_path / "backups").mkdir()
    name = "sauron-backup-20260102-030405.tar.gz"
    (tmp_path / "backups" / name).write_bytes(b"x" * 3_000_000)
    listed = panel.get("/admin/api/backup/list")
    assert "2.9 MB" in listed.text and f"/admin/api/backup/download/{name}" in listed.text and 'data-yes="Delete"' in listed.text
    assert "No backups yet" in panel.post(f"/admin/api/backup/delete/{name}").text
    wrong = panel.post("/admin/api/backup/restore", files={"backup_file": (HOSTILE, b"no archive")})
    assert "status-err" in wrong.text and not smuggled_pictures(wrong.text)
    routes._backup_status.update(state="error", message=HOSTILE)
    is_text(panel.get("/admin/api/backup/status"))
    assert panel.get("/admin/api/backup/status").status_code == 204, "nothing new, so what was said before stays"


def _chunk(text, name, doc="d1", index=1, score=.8):
    from src.retrieval.models import ChunkMetadata, RetrievedChunk
    return RetrievedChunk(text=text, score=score, metadata=ChunkMetadata(
        doc_id=doc, filename=name, doc_type="pdf", chunk_index=index, start_char=0, acl_groups=["ALL"], category="", page=3))


@pytest.mark.parametrize("step, output, words", [
    ("cache_check", {}, "No earlier answer"),
    ("classify", {"query_type": HOSTILE, "sub_tasks": [HOSTILE]}, "Kind of question"),
    ("retrieve", {"retrieved_chunks": [_chunk(HOSTILE, HOSTILE), _chunk("b", "b.pdf", "d2"), _chunk("c", "b.pdf", "d2", 2),
                                       _chunk("noted", "all", "map-reduce")]}, "3 passages from 2 documents"),
    ("enrich", {"retrieved_chunks": [_chunk(HOSTILE, "knowledge_graph", "knowledge-graph")]}, "From the knowledge graph"),
    ("enrich", {}, "Nothing was added"),
    ("synthesize", {"answer": "abc", "citations": [1, 2]}, "3 characters with 2 sources"),
])
def test_a_step_of_the_playground_shows_what_was_found_as_text(step, output, words):
    detail = routes._step_detail(step, output)
    assert words in seen(detail) and not smuggled_pictures(detail)
    if "3 passages" in words:
        assert "Page 3" in detail and "noted" in detail


def test_the_playground_names_what_went_wrong(panel, monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError(HOSTILE)
    monkeypatch.setattr("src.agent.graph.run_agent_with_trace", broken)
    monkeypatch.setattr(routes, "get_vector_store", lambda: None)
    monkeypatch.setattr(routes, "get_schema_registry", lambda: None)
    is_text(panel.post("/admin/api/playground/query", data={"question": "Which VLANs?", "play_user": "ALL"}))


def test_a_new_category_takes_the_documents_that_fit(panel, monkeypatch):
    """This stopped with an error at the first document that fitted."""
    from src.knowledge import categorizer
    from src.retrieval import vector_store
    for number in (1, 2):
        make(panel, "add_document", doc_id=f"d-{number}", filename=f"{number}.pdf", doc_type="pdf", chunk_count=1, uploaded_by="ann",
             acl_groups=["ops"], category="uncategorized")
    monkeypatch.setattr(vector_store, "VectorStore", lambda: SimpleNamespace(search=lambda **_: []))
    monkeypatch.setattr("src.ingestion.embedder.embed_query", lambda text: [0.0])
    fits = {"1.pdf": SimpleNamespace(category="guides", confidence=.9, is_new=False)}
    monkeypatch.setattr(categorizer, "categorize_document", lambda filename, **_: fits[filename])  # the second can't be sorted
    answer = panel.post("/admin/api/categories/add", data={"name": "guides"})
    assert answer.status_code == 200 and "1 document" in seen(answer.text)
    assert {d.filename: d.category for d in make(panel, "list_documents", user_groups=None)} == {"1.pdf": "guides", "2.pdf": "uncategorized"}
