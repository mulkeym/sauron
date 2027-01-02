"""The answer that a chat widget gets, as a stream of events."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src.agent.followup import Asked
from src.api import openwebui
from src.api.openwebui_stream import FAILED, said
from src.citations import citation_label, citation_place, linked_numbers
from src.config import settings
from src.generation.llm_client import LLMOutputLimitError
from src.generation.rag_chain import RAGResponse
from src.retrieval.services import NotAvailable
from src.widgets import answers, limits, pictures
from tests.test_api.test_openwebui_answer import cite

WIDGET = SimpleNamespace(id=5, slug="field-help", name="Field help", datasets=[3, 4], at_once=1, per_person=30, per_day=1000)
ANA = SimpleNamespace(name="ana@example.org", groups=["network"])
VISITOR = SimpleNamespace(name="", groups=["@everyone"])


class Query:
    """Stands in for the search and the model."""
    def __init__(self):
        self.result = RAGResponse(answer="Port 1 is the uplink [E7].", citations=[cite("E7", page=4, snippet="Port 1: WAN")], query_type="retrieval")
        self.calls, self.error, self.go, self.cancelled = [], None, asyncio.Event(), False
        self.reports = [("classify.done", None), ("checked", {"checked": 30, "useful": 12}), ("found", {"passages": 3, "documents": ["a.pdf", "b.vsdx"]}),
                        ("draft", {"text": "Port "}), ("draft", {"text": "1"}), ("draft", {"text": None}), ("checking", None)]
        self.go.set()

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        for report in self.reports:
            kwargs["activity"](*report)
        try:
            await self.go.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def query(monkeypatch):
    query = Query()
    query.recorded = []

    async def record(**values):
        query.recorded.append(values)
    monkeypatch.setattr(answers, "agent_query_streamed", query)
    monkeypatch.setattr("src.audit.activity.record_query_activity", record)
    for name in ("get_vector_store", "get_schema_registry", "get_metadata_store"):
        monkeypatch.setattr(answers, name, lambda: None)
    yield query
    assert not limits._lines


async def events(person=ANA, question="Which port?", history=(), widget=WIDGET):
    lines = [line async for line in answers.stream(widget, person, question, list(history))]
    assert all(line.endswith("\n\n") and line.count("\n") == 2 for line in lines)
    return [json.loads(line.removeprefix("data: ")) for line in lines if line.startswith("data: ")]


# Numbers and places of sources

def test_numbers_lead_to_their_source():
    sources = [cite("E7"), cite("E8")]
    assert linked_numbers("Up [E7][E8]. See [E9], [3] and `[E7]` or [a](https://x.example).", sources) == (
        "Up [1](#source-1)[2](#source-2). See [E9], [3] and `[E7]` or [a](https://x.example).")
    assert linked_numbers("", sources) == ""


def test_the_place_of_a_source_is_its_label_without_the_file():
    for source in (cite("E1", page=4), cite("E1", page=4, page_end=5, section_title="Ports"), cite("E1", source_kind="catalog"), cite("E1", source_kind="query_result")):
        assert citation_label(source) == f"{source.filename} — {citation_place(source)}"


# The events

@pytest.mark.asyncio
async def test_steps_and_then_the_answer(query):
    came = await events()
    assert [e["text"] for e in came if e["type"] == "step"] == [
        "Reading your question", "Searching the documents", "Checked 30 passages, 12 fit your question", "Found 3 passages in 2 documents. Working out the answer",
        "Writing a draft", "Checking quotes and sources"]
    assert came[-1] == {"type": "answer", "text": "Port 1 is the uplink [1](#source-1).", "notes": [], "pictures": [],
                        "sources": [{"name": "topology.pdf", "place": "page 4", "text": "Port 1: WAN", "link": ""}]}
    call = query.calls[0]
    assert (call["question"], call["user_groups"], call["dataset_ids"], call["agent_id"]) == ("Which port?", ["network"], [3, 4], "widget field-help")
    assert call.get("session_headers") is None, "The session of the chat isn't handed on"


@pytest.mark.asyncio
async def test_a_follow_up_says_how_it_was_understood(query):
    history = [{"role": "user", "content": "Which port is the uplink?"}, {"role": "assistant", "content": "Port 1"}]
    query.reports = [("understood", {"typed": "And for LAN?", "asked": Asked("Which port is for LAN?", True)})]
    came = await events(question="And for LAN?", history=history)
    assert came[1]["text"] == "Understood as: Which port is for LAN?" and query.calls[0]["conversation"] == history
    query.reports = [("understood", {"typed": "Which port?", "asked": Asked("Which port?", True)})]
    assert [e["text"] for e in await events() if e["type"] == "step"] == ["Reading your question"]


@pytest.mark.asyncio
async def test_progress_of_long_reading_replaces_itself(query):
    query.reports = [("reading", {"done": n, "total": 3}) for n in range(4)]
    came = [e for e in await events() if e["type"] == "step"][1:]
    assert {e["key"] for e in came} == {"reading"} and came[-1]["text"] == "Summarizing what was found, 3 of 3 parts done"


def test_open_webui_is_told_the_same():
    assert said("rewriting", {"reason": "unsupported_quote"}) == "Some quotes didn't match the documents. Writing it again"
    assert said("found", {"passages": 1, "documents": []}) == "Working out the answer" and said("cache_check", None) == ""


@pytest.mark.asyncio
async def test_notices_are_all_there(query):
    query.result = RAGResponse(answer="Partly.", citations=[], warnings=["Two files could not be read.", "One table was left out: a.xlsx"], query_type="retrieval")
    assert (await events())[-1]["notes"] == ["Two files could not be read.", "One table was left out: a.xlsx"]


@pytest.mark.asyncio
async def test_pictures_stand_at_their_place(query, monkeypatch):
    async def authorized(doc_id, figure_id, groups, store):
        assert groups == ["network"]
        if figure_id == "gone":
            raise FileNotFoundError
        return "doc", figure_id
    monkeypatch.setattr(pictures, "authorized_figure", authorized)
    monkeypatch.setattr(pictures, "reference", lambda doc, figure, variant: None if figure == "lost" else {
        "doc_id": "d", "figure_id": figure, "sha256": "new" if figure == "old" else figure, "source_revision": "r", "width": 20, "height": 10})
    query.result = RAGResponse(answer="Wiring [E7].\n\nEnd.", citations=[cite("E7")], query_type="retrieval", images=[
        {"doc_id": "d", "figure_id": f, "evidence_ids": ["E7"], "caption": f"Drawing {f}", "sha256": f} for f in ("gone", "old", "lost", "a", "b")])
    answer = (await events())[-1]
    assert answer["text"] == "Wiring [1](#source-1).\n\n![Drawing a](picture-0)\n\n![Drawing b](picture-1)\n\nEnd."
    assert answer["pictures"] == [{"doc": "d", "figure": f, "sha": f, "width": 20, "height": 10} for f in "ab"]


@pytest.mark.asyncio
async def test_documents_cant_bring_pictures_of_other_sites(query):
    query.result = RAGResponse(answer="![x](https://tracker.example/a.png) <img src=https://tracker.example/b.png>", citations=[cite("E7", snippet="![y](https://tracker.example/c.png)")], query_type="r")
    answer = (await events())[-1]
    assert "![" not in answer["text"] and "<img" not in answer["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error, text", [(LLMOutputLimitError("x"), openwebui.TOO_LONG), (NotAvailable("The embedding service can't be reached."), "The embedding service can't be reached."),
                                         (RuntimeError("secret path /data"), FAILED)])
async def test_an_error_says_what_happened(query, error, text):
    query.error = error
    came = await events()
    assert came[-1] == {"type": "error", "text": text} and query.recorded[0]["status"] == "error"


# The line, and leaving

@pytest.mark.asyncio
async def test_others_wait_in_line(query):
    query.go.clear()
    first = asyncio.create_task(events())
    await asyncio.sleep(.01)
    second = asyncio.create_task(events(VISITOR))
    await asyncio.sleep(.01)
    assert limits.waiting(5) == 1 and len(query.calls) == 1
    query.go.set()
    await first
    came = await second
    assert came[0] == {"type": "line", "number": 1} and came[1]["text"] == "Reading your question" and came[-1]["type"] == "answer"


@pytest.mark.asyncio
async def test_a_full_line_says_so(query, monkeypatch):
    monkeypatch.setattr(settings, "widget_longest_line", 0)
    query.go.clear()
    first = asyncio.create_task(events())
    await asyncio.sleep(.01)
    assert await events(VISITOR) == [{"type": "error", "text": "This chat is very busy right now. Ask again in a few minutes."}]
    query.go.set()
    await first
    assert len(query.recorded) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [True, False])
async def test_leaving_stops_the_work(query, waiting):
    query.go.clear()
    other = asyncio.create_task(events()) if waiting else None
    await asyncio.sleep(.01)
    stream = answers.stream(WIDGET, VISITOR, "q", [])
    await anext(stream)
    await asyncio.sleep(.01)
    await stream.aclose()
    await asyncio.sleep(.01)
    assert limits.waiting(5) == 0 and query.cancelled == (not waiting) and len(query.calls) == 1
    if other:
        query.go.set()
        await other


@pytest.mark.asyncio
async def test_a_long_wait_keeps_the_connection_open(query, monkeypatch):
    monkeypatch.setattr(answers, "KEEPALIVE_SECONDS", .01)
    query.go.clear()
    asyncio.get_running_loop().call_later(.05, query.go.set)
    assert ": keepalive\n\n" in [line async for line in answers.stream(WIDGET, ANA, "q", [])]


# What is kept

@pytest.mark.asyncio
@pytest.mark.parametrize("person, name", [(ANA, "ana@example.org"), (VISITOR, "Visitor")])
async def test_questions_are_recorded_with_their_widget(query, person, name):
    await events(person)
    kept = query.recorded[0]
    assert (kept["source"], kept["tool"], kept["username"], kept["query_text"], kept["status"]) == ("widget", "field-help", name, "Which port?", "ok")


# What the browser sends back

def test_the_earlier_chat():
    sent = [{"role": "user", "content": "Which port?"}, {"role": "assistant", "content": "Port 1 [1](#source-1)[2](#source-2).\n\n![Wiring \\[a\\]](picture-0)\n\nEnd."}]
    assert answers.history(json.dumps(sent)) == [sent[0], {"role": "assistant", "content": "Port 1 [1][2].\n\nEnd."}]
    assert answers.history("") == [] and answers.history("[]") == []
    long = [{"role": "user", "content": "x" * 50_000}] * 30
    assert answers.history(json.dumps(long)) == long


@pytest.mark.parametrize("sent", ["{", "{}", "[1]", '[{"role": "system", "content": "x"}]', '[{"role": "user"}]', '[{"role": "user", "content": ["x"]}]', "[" * 100_000])
def test_a_damaged_chat_is_refused(sent):
    with pytest.raises(ValueError):
        answers.history(sent)
