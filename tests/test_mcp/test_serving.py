"""The interface for agents can be switched on and off, moved and renamed while Sauron runs."""
import asyncio
import threading

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from src.auth.http import EndpointAuthenticationMiddleware
from src.config import settings
from src.mcp.serving import AgentInterface
from tests.test_mcp.test_http import _headers, _request

HELLO = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}


@pytest_asyncio.fixture
async def place(monkeypatch):
    for name, value in {"mcp_enabled": True, "mcp_path": "/mcp", "mcp_server_name": "sauron", "mcp_stateless_http": True}.items():
        monkeypatch.setattr(settings, name, value)
    app = FastAPI()
    app.add_middleware(EndpointAuthenticationMiddleware)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}
    agents = AgentInterface(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://sauron.example.org") as client:
        async def call(path="/mcp", method="initialize", params=HELLO):
            return await client.post(path, json=_request(method, params), headers=_headers())
        agents.call = call
        yield agents
    await agents.stop()


def name(reply):
    return reply.json()["result"]["serverInfo"]["name"]


@pytest.mark.asyncio
async def test_it_is_switched_off_and_on_again(place, monkeypatch):
    await place.fit()
    assert name(await place.call()) == "sauron"
    monkeypatch.setattr(settings, "mcp_enabled", False)
    await place.fit()
    assert (await place.call()).status_code == 404 and not place.running
    monkeypatch.setattr(settings, "mcp_enabled", True)
    await place.fit()
    assert name(await place.call()) == "sauron"
    tools = (await place.call(method="tools/list", params={})).json()["result"]["tools"]
    assert len(tools) > 5


@pytest.mark.asyncio
async def test_it_moves_to_another_address_and_gets_another_name(place, monkeypatch):
    await place.fit()
    monkeypatch.setattr(settings, "mcp_path", "/agents/sauron")
    monkeypatch.setattr(settings, "mcp_server_name", "Library")
    await place.fit()
    assert (await place.call()).status_code == 404
    assert name(await place.call("/agents/sauron")) == "Library"


@pytest.mark.asyncio
async def test_it_stays_as_it_is_if_nothing_changed(place):
    await place.fit()
    before = place.running
    await place.fit()
    assert place.running is before


@pytest.mark.asyncio
async def test_what_has_begun_is_answered(place, monkeypatch):
    begun, go_on = threading.Event(), threading.Event()

    def slow(**kwargs):
        begun.set()
        go_on.wait(5)
        return [{"found": "nothing"}]
    monkeypatch.setattr("src.mcp.server.list_sources", slow)
    await place.fit()
    asking = asyncio.create_task(place.call(method="tools/call", params={"name": "tool_list_sources", "arguments": {}}))
    assert await asyncio.to_thread(begun.wait, 5)
    monkeypatch.setattr(settings, "mcp_enabled", False)
    await asyncio.wait_for(place.fit(), 5)  # doesn't wait for it
    assert (await place.call()).status_code == 404
    go_on.set()
    answer = await asyncio.wait_for(asking, 5)
    assert answer.status_code == 200 and "nothing" in answer.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["", "/", "mcp"])
async def test_an_impossible_address_does_not_keep_sauron_from_starting(place, monkeypatch, path):
    monkeypatch.setattr(settings, "mcp_path", path)
    await place.fit()
    assert not place.running


@pytest.mark.asyncio
async def test_the_application_starts_and_stops_it():
    """As the server does it: with everything around it."""
    from src import main
    app = main.create_app()
    assert isinstance(app.state.agents, AgentInterface) and not app.state.agents.running
