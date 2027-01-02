"""The interface for agents, as the settings want it. It can be switched on and off, moved and renamed while Sauron runs."""
from __future__ import annotations

import asyncio
import logging

from src.config import settings

logger = logging.getLogger(__name__)


def _wanted() -> dict | None:
    return dict(path=settings.mcp_path.strip(), name=settings.mcp_server_name,
                stateless=settings.mcp_stateless_http) if settings.mcp_enabled else None


class _Server:
    """One MCP server. Its life has to begin and end in the same task."""

    def __init__(self, wanted: dict):
        from src.api.routes_ingest import get_metadata_store, get_schema_registry, get_vector_store
        from src.mcp.agent_registry import AgentRegistry
        from src.mcp.http import create_mcp_http_app
        from src.mcp.server import create_mcp_server
        self.wanted, self._calls, self._idle, self._ready = wanted, 0, asyncio.Event(), asyncio.Event()
        self._idle.set()
        self._over = asyncio.Event()
        self._app = create_mcp_http_app(create_mcp_server(
            vector_store=get_vector_store(), schema_registry=get_schema_registry(),
            metadata_store=get_metadata_store(), agent_registry=AgentRegistry()))

    async def __call__(self, scope, receive, send) -> None:
        self._calls += 1
        self._idle.clear()
        try:
            await self._app(scope, receive, send)
        finally:
            self._calls -= 1
            if not self._calls:
                self._idle.set()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._live())
        ready = asyncio.create_task(self._ready.wait())
        await asyncio.wait({self._task, ready}, return_when=asyncio.FIRST_COMPLETED)
        ready.cancel()
        if self._task.done():
            await self._task  # tells why

    async def _live(self) -> None:
        async with self._app.lifespan(self._app):
            self._ready.set()
            await self._over.wait()

    async def stop(self, patiently: bool = True) -> None:
        """End it, after the calls that have begun if there is time for them."""
        if patiently:
            await self._idle.wait()
        self._over.set()
        await asyncio.gather(self._task, return_exceptions=True)


class AgentInterface:
    def __init__(self, app):
        self._app, self.running, self._leaving, self._lock = app, None, set(), asyncio.Lock()

    async def fit(self) -> None:
        """Serve what the settings say now. Calls that have begun are answered by the server they reached."""
        async with self._lock:
            before, wanted = self.running, _wanted()
            if (before.wanted if before else None) == wanted:
                return
            after = None
            if wanted:
                try:
                    after = _Server(wanted)
                    await after.start()
                except ValueError as error:  # from a setting made elsewhere: the control panel doesn't accept it
                    logger.error("The interface for agents is off: %s", error)
                    after = None
            self._serve(after)
            if before:
                task = asyncio.create_task(before.stop())
                self._leaving.add(task)
                task.add_done_callback(self._leaving.discard)

    def _serve(self, server: _Server | None) -> None:
        from src.mcp.http import ROUTE, add_mcp_http_route
        routes = self._app.router.routes
        routes[:] = [route for route in routes if getattr(route, "name", "") != ROUTE]
        if server:
            add_mcp_http_route(self._app, server)
        self.running = server

    def taken(self, path: str) -> bool:
        """Whether Sauron needs this path for something else."""
        from starlette.routing import Match
        from src.mcp.http import ROUTE
        scope = {"type": "http", "method": "POST", "path": path, "root_path": "", "headers": [], "query_string": b""}
        return any(route.matches(dict(scope))[0] is not Match.NONE for route in self._app.router.routes
                   if getattr(route, "name", "") != ROUTE)

    async def stop(self) -> None:
        """When Sauron ends."""
        for task in self._leaving:
            task.cancel()
        await asyncio.gather(*self._leaving, return_exceptions=True)
        if self.running:
            await self.running.stop(patiently=False)
        self.running = None
