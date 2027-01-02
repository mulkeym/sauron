"""Every way to ask a question records what became of it, through the code that really answers."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from starlette.requests import Request

from src.agent import synthesizer
from src.agent.strategies import search
from src.audit.activity import query_activity_span
from src.db.metadata import MetadataStore
from src.generation import rag_chain
from src.generation.llm_client import LLMConnectionError
from src.generation.rag_chain import RAGResponse
from src.retrieval.models import ChunkMetadata, Citation, RetrievedChunk

QUESTION = "how is the branch router set up?"


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    """In a file, as on a server. In memory, all sessions share one connection, see test_answers.py."""
    s = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/m.db")
    await s.init()
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: s)
    yield s
    await s.engine.dispose()


async def last(store):
    return (await store.list_recent_query_activity(1))[0]


def chunk(text, doc_id="d1", **about):
    return RetrievedChunk(text=text, score=0.9, metadata=ChunkMetadata(
        doc_id=doc_id, filename="Branch design.pdf", doc_type="pdf", chunk_index=0, start_char=0,
        acl_groups=["g"], page=3, **about))


async def answered(store, reply, **state):
    seen = []

    def generate(**_):
        seen.append(1)
        return reply if isinstance(reply, str) else reply[len(seen) - 1]
    with patch.object(synthesizer, "generate", generate):
        async with query_activity_span(source="rest", tool="query", query_text=QUESTION, store=store):
            await asyncio.to_thread(synthesizer.synthesize_answer, {
                "question": QUESTION, "user_groups": ["g"], "retrieved_chunks": [chunk("The branch router has two uplinks.")],
                "sql_results": [], **state})
    return await last(store)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, result, reason", [
    ("SAURON_STATUS: answer\nThe branch router has two uplinks [E1].", "answered", ""),
    ("SAURON_STATUS: insufficient_evidence", "no_answer", "nothing_found"),
    ("SAURON_STATUS: answer\nIt has two uplinks [E9].", "no_answer", "sources_unverified"),
    ("SAURON_STATUS: answer\nIt has two uplinks.", "no_answer", "sources_unverified"),
    ("SAURON_STATUS: nonsense", "failed", "unreadable"),
])
async def test_the_answer_decides_the_result(store, reply, result, reason):
    row = await answered(store, reply)
    assert (row.result, row.reason) == (result, reason)


@pytest.mark.asyncio
async def test_without_passages_nothing_was_found(store):
    assert (await answered(store, "", retrieved_chunks=[])).reason == "nothing_found"


@pytest.mark.asyncio
async def test_no_stored_figures_is_its_own_reason(store):
    row = await answered(store, "", diagram_discovery=True)
    assert (row.result, row.reason) == ("no_answer", "no_figures")


@pytest.mark.asyncio
async def test_writing_and_checking_are_steps_of_their_own(store, monkeypatch):
    now = [0.0]
    monkeypatch.setattr("src.audit.answers.time.monotonic", lambda: now[0])

    def generate(**_):
        now[0] += 30
        return "SAURON_STATUS: answer\nThe branch router has two uplinks [E1]."
    real = synthesizer.finalize_answer

    def finalize(*args, **kwargs):
        now[0] += 2
        return real(*args, **kwargs)
    monkeypatch.setattr(synthesizer, "generate", generate)
    monkeypatch.setattr(synthesizer, "finalize_answer", finalize)
    async with query_activity_span(source="rest", tool="query", query_text=QUESTION, store=store):
        now[0] += 5
        await asyncio.to_thread(synthesizer.synthesize_answer, {
            "question": QUESTION, "user_groups": ["g"], "retrieved_chunks": [chunk("The branch router has two uplinks.")],
            "sql_results": []})
    assert (await last(store)).steps == {"searching": 5.0, "writing": 30.0, "checking": 2.0}


@pytest.mark.asyncio
async def test_checking_what_was_found_is_a_step_of_its_own(store, monkeypatch):
    now = [0.0]
    monkeypatch.setattr("src.audit.answers.time.monotonic", lambda: now[0])

    def generate(**_):
        now[0] += 7
        return "1"
    monkeypatch.setattr(search, "generate", generate)
    monkeypatch.setattr(search, "embed_queries", lambda texts: [[1.0, 0.1]])
    monkeypatch.setattr(search, "get_feedback_boosts", AsyncMock(return_value={}))
    monkeypatch.setattr("src.retrieval.prf.expand_query_with_prf", AsyncMock(side_effect=lambda q, v, *a: (q, v)))
    vectors = MagicMock(fit=lambda question, texts: [0.9])
    vectors.hybrid_search.return_value = [chunk("Two uplinks.")]
    vectors.neighbours.return_value = []
    async with query_activity_span(source="rest", tool="query", query_text=QUESTION, store=store):
        now[0] += 3
        await search.retrieve({"question": QUESTION, "user_groups": ["g"]}, vectors)
        now[0] += 1
    assert (await last(store)).steps == {"searching": 4.0, "reading": 7.0}


def cite():
    return Citation(doc_id="d1", filename="Branch design.pdf", doc_type="pdf", chunk_index=0, page=3, snippet="x", relevance=1.0)


@pytest.fixture
def pipeline(monkeypatch):
    """The whole path of a question, with a prepared answer in place of searching and writing."""
    given = SimpleNamespace(response=RAGResponse(answer="Two uplinks.", citations=[cite()], query_type="lookup"),
                            error=None, cached=None)

    async def run(**_):
        from src.audit import answers
        if given.error:
            raise given.error
        answers.made({"response_kind": "answer"})
        return given.response
    monkeypatch.setattr("src.agent.graph.run_agent_streamed", run)
    monkeypatch.setattr(rag_chain, "judged_cache_lookup", AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(
        accepted=given.cached is not None, cached=given.cached, query_vector=None, scope_revision="")))
    monkeypatch.setattr("src.figures.service.answer_images", AsyncMock(return_value=[{"figure_id": "f1"}]))
    return given


async def ask(store):
    async with query_activity_span(source="rest", tool="query", query_text=QUESTION, store=store):
        return await rag_chain.agent_query(question=QUESTION, user_groups=["g"], vector_store=None, schema_registry=None,
                                           metadata_store=store)


@pytest.mark.asyncio
async def test_sources_notes_and_pictures_are_recorded(store, pipeline):
    pipeline.response.warnings = ["The table query stopped at 50 rows, so there may be more."]
    await ask(store)
    row = await last(store)
    assert (row.result, row.reason) == ("gaps", "rows_left_out")
    assert row.sources == [{"name": "Branch design.pdf", "pages": [[3, 3]]}]
    assert row.notes == pipeline.response.warnings and row.pictures == 1


@pytest.mark.asyncio
async def test_an_answer_given_before_counts_as_answered(store, pipeline):
    pipeline.cached = {"answer": "Two uplinks.", "citations": [cite().model_dump()]}
    await ask(store)
    row = await last(store)
    assert row.result == "answered" and row.sources


async def job_done(question="q", timeout=5, **answer):
    from src.api.query_jobs import QueryJobQueue, QueryStatus
    before = asyncio.all_tasks()
    queue = QueryJobQueue()
    queue._job_timeout = timeout
    with patch("src.api.query_jobs.agent_query_streamed", **answer):
        await queue.start_worker(MagicMock(), MagicMock(), MagicMock())
        token = queue.enqueue(question=question, username="mike", groups=["g"])
        for _ in range(100):
            await asyncio.sleep(0.02)
            if queue.get_job(token).status in (QueryStatus.COMPLETE, QueryStatus.FAILED):
                break
        await asyncio.wait_for(queue._workers.queue.join(), 5)
        for worker in asyncio.all_tasks() - before:
            worker.cancel()
    return queue.get_job(token)


@pytest.mark.asyncio
async def test_jobs_record_failures_and_time_limits_with_their_kind(store):
    job = await job_done(new=AsyncMock(side_effect=LLMConnectionError("no route")))
    row = await last(store)
    assert (row.result, row.reason, row.source, row.tool) == ("failed", "model_unreachable", "rest", "query_async")
    assert "no route" not in job.error

    async def slow(**_):
        await asyncio.sleep(30)
    job = await job_done(timeout=0.05, new=slow)
    row = await last(store)
    assert (row.result, row.reason, job.error) == ("failed", "too_slow", "Query timed out")


@pytest.mark.asyncio
async def test_jobs_record_answers(store):
    async def answer(**_):
        from src.audit import answers
        answers.step("writing")
        answers.made({"response_kind": "answer"})
        return RAGResponse(answer="ok", citations=[], query_type="sweep")
    await job_done(question="which sites?", new=answer)
    row = await last(store)
    assert (row.result, row.strategy, row.query_text, row.username) == ("answered", "sweep", "which sites?", "mike")


async def played(monkeypatch, store, *, mode="full", limit=5, learn=None, **graph):
    from src.admin import routes
    monkeypatch.setattr("src.retrieval.feedback.log_feedback", learn or AsyncMock())
    monkeypatch.setattr("src.retrieval.strategy_memory.log_strategy_result", AsyncMock())
    monkeypatch.setattr(routes, "get_metadata_store", lambda: store)
    monkeypatch.setattr(routes, "get_vector_store", MagicMock())
    monkeypatch.setattr(routes, "get_schema_registry", MagicMock())
    monkeypatch.setattr(routes.settings, "async_query_timeout_seconds", limit / 2)
    monkeypatch.setattr(routes.settings, "search_time_limit_seconds", limit / 2)
    before = asyncio.all_tasks()
    lookup = AsyncMock(return_value=SimpleNamespace(accepted=False, cached=None, query_vector=None, cache_time=0,
                                                    judge_time=0, judgment={}, scope_revision=""))
    with patch("src.retrieval.query_cache.judged_cache_lookup", lookup), \
         patch("src.figures.service.answer_images", AsyncMock(return_value=[])), \
         patch("src.agent.graph.create_agent_graph", **(graph or {"new": MagicMock()})):
        response = await routes.playground_start(Request({"type": "http", "headers": []}), question=QUESTION,
                                                 play_user="mike", mode=mode, app_id=0, skip_cache="false")
        await asyncio.gather(*(asyncio.all_tasks() - before))
    return routes._playground_jobs.pop(json.loads(response.body)["query_id"])


def graph_that(give):
    class Graph:
        async def astream(self, *_, **__):
            yield {"merge": await give()}
    return MagicMock(return_value=Graph())


@pytest.mark.asyncio
async def test_the_playground_records_answers_and_sources(store, monkeypatch):
    async def found():
        return {"retrieved_chunks": [chunk("The branch router has two uplinks.")], "query_type": "lookup"}
    monkeypatch.setattr(synthesizer, "generate", lambda **_: "SAURON_STATUS: answer\nThe branch router has two uplinks [E1].")
    job = await played(monkeypatch, store, new=graph_that(found))
    assert job["step"] == "complete", job
    row = await last(store)
    assert (row.source, row.result, row.sources) == ("playground", "answered", [{"name": "Branch design.pdf", "pages": [[3, 3]]}])


@pytest.mark.asyncio
async def test_what_the_playground_learns_afterwards_costs_neither_the_answer_nor_its_time(store, monkeypatch):
    async def found():
        return {"retrieved_chunks": [chunk("The branch router has two uplinks.")], "query_type": "lookup"}

    async def slow(**_):
        await asyncio.sleep(30)
    monkeypatch.setattr(synthesizer, "generate", lambda **_: "SAURON_STATUS: answer\nThe branch router has two uplinks [E1].")
    job = await played(monkeypatch, store, limit=1.5, learn=slow, new=graph_that(found))
    assert job["step"] == "complete" and "two uplinks" in job["result_html"]
    row = await last(store)
    assert row.result == "answered" and row.duration_seconds < 1.4


@pytest.mark.asyncio
async def test_the_playground_records_failures_and_its_time_limit(store, monkeypatch):
    async def broken():
        raise LLMConnectionError("no route")

    async def slow():
        await asyncio.sleep(30)
    assert (await played(monkeypatch, store, new=graph_that(broken)))["step"] == "error"
    row = await last(store)
    assert (row.result, row.reason, row.status) == ("failed", "model_unreachable", "error")
    assert (await played(monkeypatch, store, limit=0.1, new=graph_that(slow)))["step"] == "error"
    row = await last(store)
    assert (row.result, row.reason) == ("failed", "too_slow")


@pytest.mark.asyncio
async def test_the_playground_can_search_only_the_graph(store, monkeypatch):
    monkeypatch.setattr("src.knowledge.graph_rag.query_graph", AsyncMock(return_value={"context": "Hub links to <b>branch</b>"}))
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope", AsyncMock(return_value=SimpleNamespace(
        missing_details=[], warnings=[], doc_ids=["d1"])))
    job = await played(monkeypatch, store, mode="graph_only")
    assert job["step"] == "complete", job
    assert "Hub links to &lt;b&gt;branch" in job["result_html"]
    assert (await last(store)).result == "answered"
