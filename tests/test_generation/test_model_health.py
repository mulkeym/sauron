import asyncio
import time
from unittest.mock import MagicMock

import pytest
import requests

from src.config import settings
from src.generation import llm_client, model_health
from src.generation.llm_client import LLMConnectionError, LLMError, LLMOutputLimitError, LLMTimeoutError


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    model_health.forget()
    monkeypatch.setattr(settings, "vllm_base_url", "http://models.example.org/v1")
    yield
    model_health.forget()


@pytest.fixture
def server(monkeypatch):
    """A model server whose list of models and whose model can each be on or off."""
    server = MagicMock(lists=True, writes=True, listed=0, asked=0)

    def get(url, **_):
        server.listed += 1
        if not server.lists:
            raise requests.ConnectionError("refused")
        return MagicMock(status_code=200)

    def check(*_):
        server.asked += 1
        if not server.writes:
            raise LLMConnectionError("refused")
        return []
    monkeypatch.setattr(model_health.requests, "get", get)
    monkeypatch.setattr(llm_client, "check_model", check)
    return server


def http_error(status):
    error = LLMError("refused")
    error.__cause__ = requests.HTTPError(response=MagicMock(status_code=status))
    return error


def call(monkeypatch, outcome):
    monkeypatch.setattr(llm_client, "_call_llm", MagicMock(side_effect=[outcome]))
    try:
        llm_client.generate("s", "u", extend=False)
    except LLMError:
        pass


@pytest.mark.asyncio
async def test_a_server_that_lists_its_models_works(server):
    state = await model_health.state()
    assert state["working"] is True and state["last_answer"] is None and server.asked == 0


@pytest.mark.asyncio
async def test_a_server_that_cannot_be_reached_does_not(server):
    server.lists = server.writes = False
    before = time.time()
    state = await model_health.state()
    assert state["working"] is False and before <= state["since"] <= time.time()


@pytest.mark.asyncio
async def test_it_is_not_asked_again_right_away(server, monkeypatch):
    for _ in range(3):
        await model_health.state()
    assert server.listed == 1
    monkeypatch.setattr(model_health, "CHECK_AGAIN", 0)
    await model_health.state()
    assert server.listed == 2


@pytest.mark.asyncio
async def test_a_model_that_is_off_behind_a_proxy_that_is_on(server, monkeypatch):
    monkeypatch.setattr(model_health, "CHECK_AGAIN", 0)
    server.writes = False
    call(monkeypatch, LLMConnectionError("no backend"))
    first = await model_health.state()
    assert first["working"] is False and server.asked == 1
    assert (await model_health.state())["since"] == first["since"]
    server.writes = True
    state = await model_health.state()
    assert state["working"] is True and state["last_answer"]
    await model_health.state()
    assert server.asked == 3  # Once it works, listing the models is enough.


@pytest.mark.asyncio
async def test_an_answered_question_shows_that_it_works_again(server, monkeypatch):
    server.writes = False
    call(monkeypatch, LLMTimeoutError("slow"))
    assert (await model_health.state())["working"] is False
    call(monkeypatch, "An answer")
    assert (await model_health.state())["working"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, working", [
    (LLMOutputLimitError("full"), True), (LLMError("no final answer"), True), (http_error(400), True),
    (http_error(500), False), (http_error(404), False), (http_error(401), False),
])
async def test_only_failures_of_the_server_count(server, monkeypatch, outcome, working):
    server.writes = False
    call(monkeypatch, outcome)
    assert (await model_health.state())["working"] is working


@pytest.mark.asyncio
async def test_a_server_that_hangs_does_not_hold_up_the_page(monkeypatch):
    monkeypatch.setattr(model_health, "PATIENCE", 0.05)
    monkeypatch.setattr(model_health.requests, "get", lambda *a, **k: time.sleep(0.4))
    started = time.monotonic()
    assert (await model_health.state())["working"] is None
    assert time.monotonic() - started < 0.3
    await asyncio.sleep(0.5)


@pytest.mark.asyncio
async def test_another_server_starts_afresh(server, monkeypatch):
    call(monkeypatch, LLMConnectionError("off"))
    monkeypatch.setattr(settings, "vllm_base_url", "http://other.example.org/v1")
    assert (await model_health.state())["working"] is True and server.asked == 0


@pytest.mark.asyncio
async def test_a_server_that_does_not_list_models_is_asked_for_a_word(server, monkeypatch):
    monkeypatch.setattr(model_health, "CHECK_AGAIN", 0)
    monkeypatch.setattr(model_health.requests, "get", lambda *a, **k: MagicMock(status_code=404))
    for _ in range(2):
        assert (await model_health.state())["working"] is True
    assert server.asked == 2
    server.writes = False
    assert (await model_health.state())["working"] is False


@pytest.mark.asyncio
async def test_a_server_that_is_busy_writing_is_not_down(server, monkeypatch):
    """Some servers do one thing at a time, so their list of models has to wait."""
    monkeypatch.setattr(model_health, "CHECK_AGAIN", 0)
    monkeypatch.setattr(model_health.requests, "get", MagicMock(side_effect=requests.ReadTimeout("busy")))
    with model_health.listening():
        assert (await model_health.state())["working"] is True
    assert (await model_health.state())["working"] is False, "nothing is running, so nothing explains the silence"


@pytest.mark.asyncio
async def test_a_server_that_goes_away_while_it_writes_is_down(server, monkeypatch):
    server.lists = False
    with model_health.listening():
        assert (await model_health.state())["working"] is False


@pytest.mark.asyncio
async def test_a_late_answer_about_the_old_server_says_nothing_about_the_new_one(server, monkeypatch):
    monkeypatch.setattr(model_health, "PATIENCE", 0.05)
    good = model_health.requests.get

    def get(url, **_):
        if "models.example.org" in url:
            time.sleep(0.3)
            raise requests.ConnectionError("gone")
        return good(url)
    monkeypatch.setattr(model_health.requests, "get", get)
    await model_health.state()
    with pytest.raises(LLMConnectionError), model_health.listening():
        monkeypatch.setattr(settings, "vllm_base_url", "http://other.example.org/v1")
        assert (await model_health.state())["working"] is True
        await asyncio.sleep(0.4)
        assert (await model_health.state())["working"] is True
        raise LLMConnectionError("the call to the old server failed")
    assert (await model_health.state())["working"] is True
