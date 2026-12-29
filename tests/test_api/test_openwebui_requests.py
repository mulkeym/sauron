"""What Open WebUI sends to Sauron when Sauron is one of its models."""
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import openwebui, routes_openai_compat as compat
from src.config import settings
from src.generation import llm_client
from src.generation.rag_chain import RAGResponse

HEADERS = {"X-API-Key": "application-key", "X-Sauron-Username": "alice@example.com",
           "X-Sauron-User-Groups": "engineering", "X-Sauron-Task": ""}


@pytest.fixture
def sauron(monkeypatch):
    app = FastAPI()
    app.include_router(compat.router)
    monkeypatch.setattr(settings, "api_keys", "application-key")
    monkeypatch.setattr(settings, "mcp_openwebui_trust_headers", True)
    client = TestClient(app)
    client.query = AsyncMock(return_value=RAGResponse(answer="An answer.", citations=[]))
    client.activity = AsyncMock()
    client.sent = []

    def model(messages, **kwargs):
        client.sent.append({"messages": messages, **kwargs})
        return client.reply
    client.reply = '{"title": "Failover"}'
    monkeypatch.setattr(compat, "agent_query", client.query)
    monkeypatch.setattr("src.audit.activity.record_query_activity", client.activity)
    monkeypatch.setattr(llm_client, "_call_llm", model)
    return client


def ask(client, messages, **headers):
    return client.post("/v1/chat/completions", json={"model": "sauron", "messages": messages},
                       headers={**HEADERS, **headers})


@pytest.mark.parametrize('content, text', [
    ('hi', 'hi'),
    ([{'type': 'text', 'text': 'What is this?'}, {'type': 'image_url', 'image_url': {'url': 'data:x'}}], 'What is this?'),
    ([{'type': 'text', 'text': 'One'}, {'type': 'text', 'text': 'Two'}], 'One\nTwo'),
    ([{'type': 'image_url', 'image_url': {'url': 'data:x'}}, {'type': 'text'}, 'odd'], ''),
    (None, ''),
])
def test_message_text_accepts_every_shape(content, text):
    assert openwebui.message_text(content) == text


def test_question_with_a_picture_attached_uses_the_typed_text(sauron):
    response = ask(sauron, [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "text", "text": "What does this alarm mean?"}]}])
    assert response.status_code == 200
    assert sauron.query.await_args.kwargs["question"] == "What does this alarm mean?"


def test_picture_without_a_question_explains_what_to_do(sauron):
    response = ask(sauron, [{"role": "user", "content": "Earlier question"}, {"role": "assistant", "content": "Earlier answer"},
                            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:x"}}]}])
    assert response.status_code == 400
    assert "Type a question" in response.json()["detail"]
    sauron.query.assert_not_awaited()


def test_title_job_does_not_search_documents(sauron):
    messages = [{"role": "user", "content": "Create a title for this chat: How does failover work?"}]
    response = ask(sauron, messages, **{"X-Sauron-Task": "title_generation"})
    assert response.json()["choices"][0]["message"]["content"] == '{"title": "Failover"}'
    assert sauron.sent[0]["messages"] == messages
    sauron.query.assert_not_awaited()
    sauron.activity.assert_not_awaited()


def test_title_job_hides_the_models_thinking(sauron):
    sauron.reply = '<think>The user wants a title.</think>{"title": "Failover"}'
    response = ask(sauron, [{"role": "user", "content": "Title?"}], **{"X-Sauron-Task": "title_generation"})
    assert response.json()["choices"][0]["message"]["content"] == '{"title": "Failover"}'


def test_title_job_with_no_answer_is_a_clean_error(sauron):
    sauron.reply = '<think>Still thinking'
    response = ask(sauron, [{"role": "user", "content": "Title?"}], **{"X-Sauron-Task": "title_generation"})
    assert response.status_code == 502


@pytest.mark.parametrize('missing, status', [("X-API-Key", 403), ("X-Sauron-Username", 401)])
def test_title_job_still_needs_a_key_and_a_user(sauron, missing, status):
    headers = {k: v for k, v in HEADERS.items() if k != missing}
    response = sauron.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Title?"}]},
                           headers={**headers, "X-Sauron-Task": "title_generation"})
    assert response.status_code == status
    assert sauron.sent == []


@pytest.mark.parametrize("value", ["{{TASK}}", "{{ TASK }}", "a b", "x" * 65])
def test_unfilled_task_header_is_an_error_not_an_unsourced_answer(sauron, value):
    response = ask(sauron, [{"role": "user", "content": "How do I add an edge?"}], **{"X-Sauron-Task": value})
    assert response.status_code == 400
    assert "X-Sauron-Task" in response.json()["detail"]
    assert sauron.sent == []
    sauron.query.assert_not_awaited()


def follow_up():
    return [{"role": "user", "content": "How do I add an edge?"},
            {"role": "assistant", "content": "1. Register it.\n2. Attach the template."},
            {"role": "user", "content": "explain step 2"}]


def test_follow_up_is_searched_as_a_complete_question_and_logged_as_typed(sauron):
    sauron.reply = "How do I attach the template when adding an edge?"
    assert ask(sauron, follow_up()).status_code == 200
    assert sauron.query.await_args.kwargs["question"] == "How do I attach the template when adding an edge?"
    assert sauron.query.await_args.kwargs["typed_question"] == "explain step 2"
    assert sauron.activity.await_args.kwargs["query_text"] == "explain step 2"


def test_other_apps_keep_their_question_unchanged(sauron):
    headers = {k: v for k, v in HEADERS.items() if k != "X-Sauron-Task"}
    response = sauron.post("/v1/chat/completions", json={"messages": follow_up()}, headers=headers)
    assert response.status_code == 200
    assert sauron.query.await_args.kwargs["question"] == "explain step 2"
    assert sauron.sent == []
