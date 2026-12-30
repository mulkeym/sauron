"""Asking Sauron for the page in Open WebUI."""
import json
import re

import pytest

from src.config import settings
from src.documents_page import chat, links
from tests.test_api.test_openwebui_requests import HEADERS, ask, sauron  # noqa: F401

MANAGER = {"X-Sauron-User-Groups": "network,network-owners"}


@pytest.fixture
def talk(sauron, store, monkeypatch):  # noqa: F811
    monkeypatch.setattr("src.api.routes_openai_compat.get_metadata_store", lambda: store)
    sauron.store = store

    def say(text, stream=False, history=(), **headers):
        response = sauron.post("/v1/chat/completions", headers={**HEADERS, **MANAGER, **headers}, json={
            "model": "sauron", "stream": stream, "messages": [*history, {"role": "user", "content": text}]})
        assert response.status_code == 200
        if not stream:
            return response.json()["choices"][0]["message"]["content"]
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        return "".join(e["choices"][0]["delta"].get("content", "") for e in events if e.get("choices"))
    sauron.say = say
    return sauron


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("text", ["my documents", "My Documents.", "  manage my documents ", "Upload documents!"])
def test_the_words_get_a_link(talk, text, stream):
    answer = talk.say(text, stream)
    [url] = re.findall(r"\((https://chat\.example\.com/sauron/my-documents/open/[\w-]+)\)", answer)
    assert "Network guides" in answer and "10 minutes" in answer and "once" in answer
    talk.query.assert_not_awaited()
    assert not talk.sent  # no model was asked


@pytest.mark.parametrize("text", ["How do I upload documents to the controller?", "my documents about routing", "documents",
                                  "my documents\nand more", "Where are my documents?"])
def test_longer_questions_are_questions(talk, text):
    assert "An answer." in talk.say(text)
    talk.query.assert_awaited_once()


def test_someone_who_manages_nothing_is_told_whom_to_ask(talk):
    answer = talk.say("my documents", **{"X-Sauron-User-Groups": "network"})
    assert "administrator" in answer and "open/" not in answer and "Network guides" not in answer


def test_someone_without_a_reading_group_learns_that_but_not_the_name(talk):
    answer = talk.say("my documents", **{"X-Sauron-User-Groups": "network-owners"})
    assert "can read" in answer and "administrator" in answer and "open/" not in answer and "Network guides" not in answer


def test_names_of_datasets_cannot_format_the_answer(talk):
    import asyncio
    asyncio.run(talk.store.change(talk.store.guides, name="Guides](https://evil.example) <img src=x> ![a](b)"))
    answer = talk.say("my documents")
    assert "](https://evil" not in answer and "<img" not in answer and "![a]" not in answer


def test_without_its_settings_the_page_is_not_offered(talk, monkeypatch):
    monkeypatch.setattr(settings, "figure_link_signing_secret", "")
    answer = talk.say("my documents")
    assert "isn't set up" in answer and "administrator" in answer and "Settings → My documents" in answer and "open/" not in answer


def test_no_link_reaches_a_model(talk):
    answer = talk.say("my documents")
    token = re.search(r"open/([\w-]+)", answer)[1]
    past = [{"role": "user", "content": "my documents"}, {"role": "assistant", "content": answer}]
    talk.say("How does failover work?", history=past)
    assert token not in str(talk.query.await_args) + str(talk.sent) and "How does failover work?" in str(talk.query.await_args)
    ask(talk, [{"role": "user", "content": f"Make a title for this chat: {answer}"},
               {"role": "user", "content": [{"type": "text", "text": answer}]}], **{"X-Sauron-Task": "title_generation"})
    assert "Make a title" in str(talk.sent[-1]) and token not in str(talk.sent)


@pytest.mark.asyncio
async def test_no_link_reaches_a_model_while_streaming(store, monkeypatch):
    """The streamed answer gets its history from the same place."""
    from src.api import routes_openai_compat as compat
    from starlette.requests import Request
    seen = {}

    def stream(**kwargs):
        seen.update(kwargs)

        async def nothing():
            yield ""
        return nothing()
    monkeypatch.setattr(compat.openwebui_stream, "stream_answer", stream)
    monkeypatch.setattr(settings, "mcp_openwebui_trust_headers", True)
    monkeypatch.setattr(settings, "api_keys", "application-key")
    url = await links.new_link(store, "ana", ["network"])
    http = Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]})
    await compat.chat_completions(compat.ChatCompletionRequest(stream=True, messages=[
        {"role": "assistant", "content": f"[Open]({url})"}, {"role": "user", "content": "And now?"}]), http, "", "")
    assert url.rsplit("/", 1)[1] not in str(seen) and "[Open](" in str(seen["conversation"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_the_page_is_no_part_of_the_conversation(store, monkeypatch, stream):
    """After "my documents", "list files" was taken for a question about how to use that page."""
    from src.api import routes_openai_compat as compat
    from src.generation.rag_chain import RAGResponse
    from starlette.requests import Request
    seen = {}

    async def nothing():
        yield ""

    async def query(**kwargs):
        seen.update(kwargs)
        return RAGResponse(answer="x", citations=[])
    monkeypatch.setattr(compat.openwebui_stream, "stream_answer", lambda **kwargs: seen.update(kwargs) or nothing())
    monkeypatch.setattr(compat, "agent_query", query)
    monkeypatch.setattr(settings, "mcp_openwebui_trust_headers", True)
    monkeypatch.setattr(settings, "api_keys", "application-key")
    http = Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]})
    turns = [("user", "What is BFD?"), ("assistant", "A check."), ("user", " My documents. "), ("assistant", "[Open My documents](x)"),
             ("user", "What is OMP?"), ("assistant", "A protocol."),
             *[("user", "upload documents"), ("assistant", "[Open My documents](y)")] * 4, ("user", "list files")]
    await compat.chat_completions(compat.ChatCompletionRequest(
        stream=stream, messages=[{"role": r, "content": c} for r, c in turns]), http, "", "")
    assert [m["content"] for m in seen["conversation"]] == ["What is BFD?", "A check.", "What is OMP?", "A protocol."]
    assert seen["question"] == "list files"


@pytest.mark.asyncio
async def test_all_groups_manage_every_dataset(store):
    from types import SimpleNamespace
    assert "Network guides" in await chat.answer("my documents", SimpleNamespace(username="job", groups=["ALL"]), store)
    assert await chat.answer("something else", SimpleNamespace(username="job", groups=["ALL"]), store) is None
