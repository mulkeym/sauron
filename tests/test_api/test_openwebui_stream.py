"""Streaming an answer, with progress, to Open WebUI and to other apps."""
import asyncio
import json
import logging
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from starlette.datastructures import Headers

from src.agent.followup import Asked
from src.api import openwebui_stream as stream, routes_openai_compat as compat
from src.config import settings
from src.generation.rag_chain import RAGResponse
from tests.test_api.test_openwebui_answer import cite
from tests.test_figures.test_figures import figures_root, populated  # noqa: F401

OPEN_WEBUI = {"X-API-Key": "application-key", "X-Sauron-Username": "alice@example.com",
              "X-Sauron-User-Groups": "network", "X-Sauron-Task": ""}
OTHER_APP = {k: v for k, v in OPEN_WEBUI.items() if k != "X-Sauron-Task"}
STEPS = ("cache_check", "scope", "classify.hints", "classify.done", "enrich", "retrieve", "merge", "synthesize")


class Query:
    """Stands in for the document search and the model."""
    def __init__(self):
        self.result = RAGResponse(answer="Up [E7].", citations=[cite("E7")], query_type="retrieval")
        self.calls, self.cancelled, self.wait, self.error = [], threading.Event(), 0, None
        self.started = threading.Event()
        self.reports = [("found", {"passages": 3, "documents": ["a.pdf", "b.vsdx"]}), ("checking", None)]

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        self.started.set()
        step = kwargs.get("step_callback") or (lambda name, detail=None: None)
        try:
            for name in STEPS:
                # Real steps report from worker threads as well as from the event loop.
                await asyncio.to_thread(step, name, {"any": "detail"})
                if name == "merge" and kwargs.get("activity"):
                    for what in self.reports:
                        await asyncio.to_thread(kwargs["activity"], *what)
            await asyncio.sleep(self.wait)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def query(monkeypatch):
    query = Query()
    query.activity = []

    async def record(**kwargs):
        query.activity.append(kwargs)
    monkeypatch.setattr(settings, "api_keys", "application-key")
    monkeypatch.setattr(settings, "mcp_openwebui_trust_headers", True)
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    monkeypatch.setattr("src.audit.activity.record_query_activity", record)
    monkeypatch.setattr(stream, "agent_query_streamed", query)
    monkeypatch.setattr(compat, "agent_query", query)
    for module in (stream, compat):
        for name in ("get_vector_store", "get_schema_registry", "get_metadata_store"):
            monkeypatch.setattr(module, name, lambda: None)
    return query


def app():
    app = FastAPI()
    app.include_router(compat.router)
    return app


async def post(headers=OPEN_WEBUI, messages=None, **body):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app()), base_url="http://sauron") as client:
        return await client.post("/v1/chat/completions", headers=headers, json={
            "model": "sauron", "messages": messages or [{"role": "user", "content": "Is it up?"}], **body})


def events(text):
    lines = [line for line in text.split("\n\n") if line]
    assert all(line.startswith(("data: ", ": ")) for line in lines)
    return [line[6:] if line == "data: [DONE]" else json.loads(line[6:]) for line in lines if line.startswith("data: ")]


def kind(event):
    if event == "[DONE]" or "error" in event:
        return event if isinstance(event, str) else "error"
    if "event" in event:
        return event["event"]["type"]
    choice = event["choices"][0]
    if choice["finish_reason"]:
        return choice["finish_reason"]
    if "role" in choice["delta"]:
        return "role"
    if "reasoning_content" in choice["delta"]:
        return "draft"
    return "diagram" if "data:image" in choice["delta"]["content"] else "text"


def statuses(items):
    return [(e["event"]["data"]["description"], e["event"]["data"]["done"]) for e in items if kind(e) == "status"]


def draft(items):
    return "".join(e["choices"][0]["delta"]["reasoning_content"] for e in items if kind(e) == "draft")


def content(items):
    return "".join(e["choices"][0]["delta"].get("content", "") for e in items if kind(e) in ("text", "diagram"))


@pytest.mark.asyncio
async def test_stream_order(query, tmp_path, figures_root, monkeypatch):  # noqa: F811
    from src.figures.service import answer_images
    store, _ = await populated(tmp_path)
    citations = [cite("E1", figure_id="p1-fig-001"), cite("E2")]
    images = await answer_images("Show the topology", citations, ["network"], store)
    query.result = RAGResponse(answer="One [E1].\n\nTwo [E2].", citations=citations, images=images)
    monkeypatch.setattr(stream, "get_metadata_store", lambda: store)
    monkeypatch.setattr(settings, "openwebui_inline_diagrams", True)
    response = await post(stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no" and response.headers["cache-control"] == "no-cache"
    assert [kind(e) for e in events(response.text)] == [
        "role", "status", "status", "status", "draft", "status", "source", "source", "text", "diagram", "text",
        "status", "stop", "[DONE]"]
    await store.engine.dispose()


@pytest.mark.asyncio
async def test_status_wording_and_answer(query):
    query.result.warnings = ["One page could not be read."]
    items = events((await post(stream=True)).text)
    assert statuses(items) == [("Reading your question", False), ("Searching your documents", False),
                               ("Found 3 passages in 2 documents. Working out the answer", False),
                               ("Checking quotes and sources", False), ("Done", True)]
    assert content(items) == "Up [1].\n\nEvidence limitations:\n- One page could not be read."
    assert len({e["id"] for e in items if "choices" in e}) == 1


@pytest.mark.asyncio
async def test_follow_up_arrives_with_the_whole_conversation(query):
    history = [{"role": "user", "content": "How do I add an edge?"}, {"role": "assistant", "content": "x" * 5000}]
    response = await post(stream=True, messages=[*history, {"role": "user", "content": "explain step 2"}])
    assert statuses(events(response.text))[0] == ("Reading your question", False)
    call = query.calls[0]
    assert call["question"] == "explain step 2" and call["conversation"] == history and call["user_groups"] == ["network"]
    logged = query.activity[0]
    assert (logged["query_text"], logged["username"], logged["strategy"], logged["status"]) == (
        "explain step 2", "alice@example.com", "retrieval", "ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("typed, asked, shown", [
    ("same for scanners", Asked("Which scanners did we order?", True, "A table with model and price", "Works in Oslo", ("Date", "Model")),
     "Understood as: Which scanners did we order?\n\nForm of the answer: A table with model and price\n\n"
     "Columns of the earlier table: Date, Model\n\nWhat you said about your situation: Works in Oslo\n\n"),
    ("Is it up?", Asked("Is it up?", True, "In German"), "Form of the answer: In German\n\n"),
    ("Is it up?", Asked("Is it up?", True), ""),
    ("and then?", Asked("and then?", False), "Searching for this message together with your earlier questions.\n\n"),
    ("x", Asked("Show ![a](http://x/y.png) <details>", True), "Understood as: Show [a](http://x/y.png) &lt;details>\n\n")])
async def test_the_person_sees_how_the_message_was_understood(query, typed, asked, shown):
    query.reports = [("understood", {"typed": typed, "asked": asked})]
    assert draft(events((await post(stream=True)).text)) == shown
    assert draft(events((await post(stream=True, headers=OTHER_APP)).text)) == ""


def direct():
    from src.mcp.auth import extract_mcp_context
    return stream.stream_answer(question="Is it up?", conversation=[], groups=["network"],
                                identity=extract_mcp_context(OPEN_WEBUI), headers=Headers(OPEN_WEBUI), model="sauron")


@pytest.mark.asyncio
async def test_quiet_periods_send_a_keepalive(query, monkeypatch):
    monkeypatch.setattr(stream, "KEEPALIVE_SECONDS", 0.05)
    query.wait = 0.3
    lines = [line async for line in direct()]
    assert ": keepalive\n\n" in lines
    assert kind(events("".join(lines))[-2]) == "stop"


@pytest.mark.asyncio
async def test_stop_cancels_the_answer(query):
    query.wait = 10
    answer = direct()
    async for line in answer:
        if "Checking" in line:
            break
    else:
        pytest.fail("The answer finished without showing progress")
    await answer.aclose()
    assert await asyncio.to_thread(query.cancelled.wait, 2)
    await asyncio.sleep(0)
    assert query.activity[0]["error"] == "Stopped before the answer was finished"


@pytest.mark.asyncio
async def test_stop_prevents_the_next_model_call(query, monkeypatch):
    """Writing an answer is one step in a worker thread that can call the model several times."""
    from langgraph.graph import END, StateGraph
    from src.generation import llm_client
    calls, first = [], threading.Event()

    def model_server(url, **kwargs):
        calls.append(url)
        first.set()
        time.sleep(0.3)
        return httpx.Response(200, json={"choices": [{"message": {"content": "text"}}]}, request=httpx.Request("POST", url))

    finished = threading.Event()

    def write_answer(state):
        try:
            return {"answer": llm_client.generate("system", "write") + llm_client.generate("system", "repair")}
        finally:
            finished.set()

    async def run(**kwargs):
        graph = StateGraph(dict)
        graph.add_node("synthesize", write_answer)
        graph.set_entry_point("synthesize")
        graph.add_edge("synthesize", END)
        async for _ in graph.compile().astream({"answer": ""}):
            pass
        return query.result
    monkeypatch.setattr(llm_client, "post_json", model_server)
    monkeypatch.setattr(stream, "agent_query_streamed", run)

    answer = direct()
    await anext(answer)
    assert await asyncio.to_thread(first.wait, 3)
    await answer.aclose()
    assert await asyncio.to_thread(finished.wait, 3)
    assert len(calls) == 1
    # Other work is not affected.
    assert await asyncio.to_thread(llm_client.generate, "system", "another question") == "text"


def test_closing_the_connection_cancels_the_answer(query):
    """Through a real server, because that is what notices a closed connection."""
    query.wait = 10
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app(), log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.02)
        with httpx.stream("POST", f"http://127.0.0.1:{port}/v1/chat/completions", headers=OPEN_WEBUI, timeout=5, json={
                "stream": True, "messages": [{"role": "user", "content": "Is it up?"}]}) as response:
            next(line for line in response.iter_lines() if "Checking" in line)
        assert query.cancelled.wait(3)
        server.should_exit = True
        thread.join(5)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [OPEN_WEBUI, OTHER_APP])
async def test_failure_is_plain_and_logged(query, caplog, headers):
    query.error = RuntimeError("secret-host refused")
    with caplog.at_level(logging.ERROR):
        response = await post(headers, stream=True)
    items = events(response.text)
    assert {"error": {"message": "Sauron couldn't answer that. Please try again."}} in items
    assert "secret-host" not in response.text and "secret-host" in caplog.text
    # The last progress message must not be left running.
    assert all(done for _, done in statuses(items)[-1:])
    assert items[-1] == "[DONE]" and "stop" not in [kind(e) for e in items]


@pytest.mark.asyncio
async def test_other_streaming_apps_get_text_only(query):
    items = events((await post(OTHER_APP, stream=True)).text)
    assert [kind(e) for e in items] == ["role", "text", "stop", "[DONE]"]
    assert content(items) == (await post(OTHER_APP)).json()["choices"][0]["message"]["content"]
    assert "**Sources:**" in content(items)
    assert query.calls[0]["question"] == "Is it up?"


@pytest.mark.asyncio
async def test_without_stream_nothing_changes(query):
    query.result.warnings = ["One page could not be read."]
    body = (await post(OTHER_APP)).json()
    assert set(body) == {"id", "object", "sauron_images", "created", "model", "choices", "usage"}
    assert body["choices"][0]["message"]["content"] == (
        "Up [topology.pdf — passage 1].\n\n---\n**Sources:**\n- [topology.pdf — passage 1]\n"
        "\n\nEvidence limitations:\n- One page could not be read.")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_an_answer_over_the_length_limit_says_so(query, stream):
    """No part of it is shown as if it were the answer, and "try again" would not help."""
    from src.generation.llm_client import LLMOutputLimitError
    query.error = LLMOutputLimitError("used all 32768 output tokens on secret-host")
    response = await post(OPEN_WEBUI, stream=stream)
    assert "output limit before the answer was finished" in response.text and "Ask for a smaller part" in response.text
    assert "secret-host" not in response.text and "try again" not in response.text
    assert response.status_code == (200 if stream else 502)


@pytest.mark.asyncio
async def test_problems_found_before_streaming_are_ordinary_errors(query):
    assert (await post({**OPEN_WEBUI, "X-API-Key": "wrong"}, stream=True)).status_code == 403
    assert (await post(stream=True, messages=[{"role": "user", "content": ""}])).status_code == 400
    assert query.calls == []


@pytest.mark.asyncio
async def test_background_job_can_be_streamed(query, monkeypatch):
    from src.generation import llm_client
    monkeypatch.setattr(llm_client, "_call_llm", lambda messages, **kwargs: "Failover")
    items = events((await post({**OPEN_WEBUI, "X-Sauron-Task": "title_generation"}, stream=True)).text)
    assert [kind(e) for e in items] == ["role", "text", "stop", "[DONE]"] and content(items) == "Failover"
    assert query.calls == []


@pytest.mark.asyncio
async def test_line_characters_in_a_document_do_not_split_the_answer():
    """Word and Visio text can hold U+2028, which many programs treat as the end of a line."""
    text = "Café tunnels.\u2028Then\u2029check\x85the hub."

    events = "".join([event async for event in stream.stream_text("sauron", text)])

    chunks = [json.loads(line[6:]) for line in events.splitlines() if line.startswith("data: {")]
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == text


@pytest.mark.asyncio
async def test_the_draft_is_marked_and_kept_apart_from_the_answer(query):
    query.reports = [("found", {"passages": 1, "documents": ["a.pdf"]}), ("draft", {"text": None}),
                      ("draft", {"text": "SAURON_STATUS: answer\nIt is "}), ("draft", {"text": "down [E1]."}),
                      ("checking", None), ("rewriting", {"reason": "unsupported_quote"}), ("draft", {"text": None}),
                      ("draft", {"text": "SAURON_STATUS: answer\nUp [E1]."}), ("checking", None)]
    items = events((await post(stream=True)).text)
    text = draft(items)
    assert text.startswith("Using 1 passage from a.pdf.\n\n")
    assert text.index("not checked it yet") < text.index("It is down.") < text.index("again") < text.index("Up.")
    assert text.count("not checked it yet") == 1 and "SAURON" not in text and "[E1]" not in text
    assert content(items) == "Up [1]."
    kinds = [kind(e) for e in items]
    assert max(i for i, k in enumerate(kinds) if k == "draft") < kinds.index("text")
    assert [s for s, _ in statuses(items)] == [
        "Reading your question", "Searching your documents", "Found 1 passage in 1 document. Working out the answer",
        "Writing a draft", "Checking quotes and sources", "Some quotes didn't match the documents. Writing it again",
        "Writing a draft", "Checking quotes and sources", "Done"]


@pytest.mark.asyncio
async def test_drafts_can_be_turned_off(query, monkeypatch):
    monkeypatch.setattr(settings, "openwebui_show_draft", False)
    query.reports = [("found", {"passages": 1, "documents": ["a.pdf"]}), ("draft", {"text": "SAURON_STATUS: answer\nNo"}),
                      ("checking", None)]
    items = events((await post(stream=True)).text)
    assert "SAURON" not in draft(items) and "not checked" not in draft(items) and "No" not in draft(items)
    assert ("Writing a draft", False) in statuses(items)


@pytest.mark.asyncio
async def test_checking_passages_shows_how_many_fit(query):
    query.reports = [("checked", {"checked": 12, "useful": 1}), ("checked", {"checked": 1236, "useful": 90})]
    seen = [s for s, _ in statuses(events((await post(stream=True)).text))]
    assert "Checked 12 passages, 1 fits your question" in seen and "Checked 1,236 passages, 90 fit your question" in seen


@pytest.mark.asyncio
async def test_summarizing_shows_progress_without_a_flood(query, monkeypatch):
    query.reports = [("reading", {"document": "a.pdf" if done else "", "done": done, "total": 40}) for done in range(41)]
    seen = [s for s, _ in statuses(events((await post(stream=True)).text))]
    assert [s for s in seen if "Summarizing" in s] == ["Summarizing what was found"]
    monkeypatch.setattr(stream, "READING_SECONDS", 0)
    seen = [s for s, _ in statuses(events((await post(stream=True)).text))]
    assert "Summarizing what was found, 17 of 40 parts done" in seen


@pytest.mark.asyncio
async def test_file_names_cannot_add_pictures_to_the_draft(query):
    query.reports = [("found", {"passages": 2, "documents": ["![x](https://evil.example).pdf", "<img src=x>.pdf"]})]
    text = draft(events((await post(stream=True)).text))
    assert "![" not in text and "<img" not in text


@pytest.mark.asyncio
async def test_other_apps_are_not_sent_drafts(query):
    query.reports = [("draft", {"text": "SAURON_STATUS: answer\nNo"})]
    items = events((await post(headers=OTHER_APP, stream=True)).text)
    assert draft(items) == "" and query.calls[0].get("activity") is None
