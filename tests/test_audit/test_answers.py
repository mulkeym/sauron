import asyncio
import threading

import pytest
import pytest_asyncio

from src.audit import answers
from src.audit.activity import query_activity_span, running_questions
from src.db.metadata import MetadataStore
from src.retrieval.models import Citation


@pytest_asyncio.fixture
async def store(tmp_path):
    """In a file, as on a server. In memory, all sessions share one connection, and the end of one undoes what another hasn't saved yet."""
    s = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/m.db")
    await s.init()
    yield s
    await s.engine.dispose()


def cite(name="Routing design.pdf", page=None, page_end=None, doc_id="d1"):
    return Citation(doc_id=doc_id, filename=name, doc_type="pdf", chunk_index=0, page=page, page_end=page_end,
                    snippet="text", relevance=1.0)


async def recorded(store, work, **about):
    async with query_activity_span(source="openai", tool="chat.completions", query_text="q", store=store, **about):
        work()
    return (await store.list_recent_query_activity(1))[0]


@pytest.mark.parametrize("made, result, reason", [
    ({"response_kind": "answer"}, "answered", ""),
    ({"response_kind": "clarification"}, "asked_back", ""),
    ({"response_kind": "insufficient_evidence"}, "no_answer", "nothing_found"),
    ({"response_kind": "insufficient_evidence", "validation_reason": "unsupported_quote"}, "no_answer", "quotes_unverified"),
    ({"response_kind": "insufficient_evidence", "validation_reason": "sources_unverified"}, "no_answer", "sources_unverified"),
    ({"response_kind": "insufficient_evidence", "validation_reason": "no_figures"}, "no_answer", "no_figures"),
    ({"response_kind": "insufficient_evidence", "validation_reason": "invalid_answer_format"}, "failed", "unreadable"),
    ({"response_kind": "answer", "validation_reason": "source_excerpt_fallback"}, "gaps", "excerpts_only"),
])
@pytest.mark.asyncio
async def test_the_result_is_what_the_answer_really_was(store, made, result, reason):
    row = await recorded(store, lambda: answers.made(made))
    assert (row.result, row.reason, row.status) == (result, reason, "ok")


@pytest.mark.parametrize("warning, reason", [
    ("2 quotations or commands were left out of this answer, because they were not found word for word.", "quotes_left_out"),
    ("1 quotation or command was left out of this answer, because it was not found word for word.", "quotes_left_out"),
    ("Only the first 40 of the 90 table rows found fit into this answer, so it may be incomplete.", "rows_left_out"),
    ("The table query stopped at 50 rows, so there may be more.", "rows_left_out"),
    ("The search stopped at its time limit of 15 min, so this answer may be incomplete. By then, 36 of the 120 passages found were checked.", "search_stopped"),
    ("12 of the 30 passages found didn't fit, so this answer may be incomplete. A narrower question leaves more room.", "documents_unread"),
    ("The summaries of the files were too long to use in full, so this answer may be incomplete.", "documents_unread"),
    ("The question has 7 parts, and only the first 4 got a search of their own, so this answer may be incomplete.", "parts_left_out"),
    ("The type of question could not be determined, so only the best matching passages were used.", "kind_unknown"),
    ("Diagram search was unavailable; text retrieval remains available.", "search_failed"),
    ("The cited diagram image is unavailable; its indexed description is included in the evidence.", "picture_missing"),
])
@pytest.mark.asyncio
async def test_an_answer_that_misses_something_has_gaps(store, warning, reason):
    def work():
        answers.made({"response_kind": "answer"})
        answers.sent([cite()], [warning], [])
    row = await recorded(store, work)
    assert (row.result, row.reason, row.notes) == ("gaps", reason, [warning])


@pytest.mark.asyncio
async def test_the_gaps_are_known_by_the_words_the_pipeline_really_uses(store):
    from src.agent.graph import GRAPH_UNAVAILABLE
    from src.agent.strategies.document_reading import unread_warning
    from src.agent.strategies.structured import LOOKUP_FAILED, stopped_early
    from src.retrieval.stored_tables import UNREADABLE, only_matching_rows
    assert answers.gap(GRAPH_UNAVAILABLE) == answers.gap(LOOKUP_FAILED) == answers.gap(UNREADABLE) == "search_failed"
    assert answers.gap(unread_warning([("Routing design.pdf", 1, 3)], True)) == "documents_unread"
    assert answers.gap(stopped_early("SELECT 1 LIMIT 2", [{}, {}], "which?")) == "rows_left_out"
    assert answers.gap(only_matching_rows(12, "Sites.xlsx, table 1", 4300)) == "rows_left_out"


@pytest.mark.parametrize("note", [
    "Supplemental generated context was limited to prioritize original source passages.",
    "Mermaid component view: network connections and arrow direction are not reconstructed.",
])
@pytest.mark.asyncio
async def test_notes_that_come_with_complete_answers_are_kept_but_are_no_gaps(store, note):
    def work():
        answers.made({"response_kind": "answer"})
        answers.sent([cite()], [note], [])
    row = await recorded(store, work)
    assert (row.result, row.reason, row.notes) == ("answered", "", [note])


@pytest.mark.asyncio
async def test_a_refusal_stays_a_refusal_whatever_else_was_left_out(store):
    def work():
        answers.made({"response_kind": "insufficient_evidence", "validation_reason": "unsupported_quote"})
        answers.sent([], ["The table query stopped at 50 rows, so there may be more."], [])
    assert (await recorded(store, work)).result == "no_answer"


@pytest.mark.asyncio
async def test_sources_name_each_file_once_with_its_pages_and_leave_out_combined_notes(store):
    def work():
        answers.made({"response_kind": "answer"})
        answers.sent([cite(page=4), cite("Address plan.xlsx", doc_id="d2"), cite(page=2, page_end=3), cite(page=4),
                      cite("knowledge_graph", doc_id="knowledge-graph")], [], [{"figure_id": "f"}, {"figure_id": "g"}])
    row = await recorded(store, work)
    assert row.sources == [{"name": "Routing design.pdf", "pages": [[4, 4], [2, 3]]}, {"name": "Address plan.xlsx", "pages": []}]
    assert row.pictures == 2


@pytest.mark.asyncio
async def test_steps_follow_one_another_and_add_up_to_the_whole_time(store, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(answers.time, "monotonic", lambda: now[0])

    def later(seconds):
        now[0] += seconds

    def work():
        later(10)
        answers.step("reading"); later(20)
        answers.step("searching"); later(1)
        answers.step("writing"); later(40)
        answers.step("checking"); later(5)
        answers.made({"response_kind": "answer"})
    row = await recorded(store, work)
    assert row.steps == {"searching": 11.0, "reading": 20.0, "writing": 40.0, "checking": 5.0}
    assert row.duration_seconds == 76.0


@pytest.mark.asyncio
async def test_steps_from_worker_threads_count_for_their_own_question(store):
    async def ask(name, reason):
        async with query_activity_span(source="rest", tool="query", query_text=name, store=store):
            def work():
                answers.step("writing")
                answers.made({"response_kind": "insufficient_evidence", "validation_reason": reason})
            await asyncio.to_thread(work)
    await asyncio.gather(ask("one", "unsupported_quote"), ask("two", "no_figures"))
    rows = {r.query_text: r.reason for r in await store.list_recent_query_activity(5)}
    assert rows == {"one": "quotes_unverified", "two": "no_figures"}


@pytest.mark.parametrize("error, reason", [
    ("LLMOutputLimitError", "too_long"), ("LLMTimeoutError", "too_slow"), ("LLMConnectionError", "model_unreachable"),
    ("LLMError", "model_error"),
])
@pytest.mark.asyncio
async def test_a_failure_says_what_kind_it_was(store, error, reason):
    from src.generation import llm_client
    with pytest.raises(llm_client.LLMError):
        async with query_activity_span(source="rest", tool="query", query_text="q", store=store):
            raise getattr(llm_client, error)("no")
    row = (await store.list_recent_query_activity(1))[0]
    assert (row.result, row.reason, row.status, row.error) == ("failed", reason, "error", "no")


@pytest.mark.asyncio
async def test_other_failures_and_deadlines(store):
    for error, reason in ((TimeoutError(), "too_slow"), (KeyError("x"), "internal")):
        with pytest.raises(type(error)):
            async with query_activity_span(source="rest", tool="query", query_text="q", store=store):
                raise error
        assert (await store.list_recent_query_activity(1))[0].reason == reason


@pytest.mark.asyncio
async def test_a_question_that_was_stopped_is_no_failure(store):
    started = asyncio.Event()

    async def ask():
        async with query_activity_span(source="openai", tool="chat.completions", query_text="q", store=store):
            started.set()
            await asyncio.sleep(30)
    task = asyncio.create_task(ask())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = (await store.list_recent_query_activity(1))[0]
    assert (row.result, row.reason) == ("stopped", "")


@pytest.mark.asyncio
async def test_a_call_that_answers_nothing_has_no_result(store):
    row = await recorded(store, lambda: None)
    assert row.result == ""


@pytest.mark.asyncio
async def test_outside_a_question_nothing_is_recorded():
    answers.step("writing")
    answers.made({"response_kind": "answer"})
    answers.sent([], [], [])


@pytest.mark.asyncio
async def test_running_questions_are_known_until_they_end(store):
    assert running_questions() == []
    async with query_activity_span(source="openai", tool="chat.completions", query_text="q", store=store):
        async with query_activity_span(source="mcp", tool="list_sources", store=store):
            (seconds,) = running_questions()
            assert 0 <= seconds < 5
    assert running_questions() == []
    with pytest.raises(ValueError):
        async with query_activity_span(source="rest", tool="query", query_text="q", store=store):
            raise ValueError()
    assert running_questions() == []


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_saved_does_not_stop_the_answer():
    class Broken:
        async def add_query_activity(self, **_):
            raise RuntimeError("disk full")
    async with query_activity_span(source="rest", tool="query", query_text="q", store=Broken()):
        answers.made({"response_kind": "answer"})
    assert running_questions() == []


def test_only_one_thread_at_a_time_changes_a_record():
    record = answers.Record()
    threads = [threading.Thread(target=lambda: [record.step(n) for n in ("writing", "checking") * 200]) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    record.close()
    assert set(record.steps) <= {"searching", "writing", "checking"}
