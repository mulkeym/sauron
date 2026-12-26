"""Stream an answer to a chat app, showing progress while it is prepared.

Sauron checks an answer before anyone sees it, so the text arrives all at once
at the end. That can take minutes. Open WebUI is told what is happening on the
way; other apps only see their connection kept open.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator

from src.agent.followup import standalone_question
from src.api import openwebui
from src.api.routes_ingest import get_metadata_store, get_schema_registry, get_vector_store
from src.generation.llm_client import llm_session, stop_model_calls_on_cancel
from src.generation.rag_chain import agent_query_streamed

logger = logging.getLogger(__name__)

HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
KEEPALIVE_SECONDS = 15
FAILED = "Sauron couldn't answer that. Please try again."
STOPPED = "Stopped before the answer was finished"

# Sauron reports most steps as they finish, so each one names what starts next.
STAGES = {"classify.done": "Searching your documents", "merge": "Writing and checking the answer"}

# The event loop does not keep a running task alive by itself.
_running: set[asyncio.Task] = set()


def _line(data: dict) -> str:
    # Escaped, because document text can hold characters that some programs
    # treat as the end of a line. They would cut the event in two.
    return f"data: {json.dumps(data)}\n\n"


def _status(description: str, *, done: bool = False) -> str:
    return _line({"event": {"type": "status", "data": {"description": description, "done": done}}})


class _Reply:
    """The text of one reply, as OpenAI-style chunks."""
    def __init__(self, model: str):
        self.base = {"id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion.chunk",
                     "created": int(time.time()), "model": model}

    def chunk(self, delta: dict, finish_reason: str | None = None) -> str:
        return _line({**self.base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]})

    def start(self) -> str:
        return self.chunk({"role": "assistant", "content": ""})

    def end(self) -> str:
        return self.chunk({}, "stop") + "data: [DONE]\n\n"


async def stream_text(model: str, text: str) -> AsyncIterator[str]:
    """Stream text that is already complete."""
    reply = _Reply(model)
    yield reply.start()
    yield reply.chunk({"content": text})
    yield reply.end()


async def _prepare(reply: _Reply, step, *, question, conversation, groups, identity, headers) -> list[str]:
    """Answer the question and return everything left to send."""
    from src.audit.activity import query_activity_span
    agent_id = identity.agent_id or identity.username
    for_open_webui = openwebui.is_open_webui(headers)
    store = get_metadata_store()
    async with query_activity_span(source="openai", tool="chat.completions", username=identity.username,
                                   user_groups=list(groups), query_text=question) as span:
        with stop_model_calls_on_cancel():
            search_question = question
            if for_open_webui:
                with llm_session(headers=headers, agent_id=agent_id):
                    search_question = await standalone_question(question, conversation)
            result = await agent_query_streamed(
                question=search_question, typed_question=question,
                conversation=[{**m, "content": m["content"][:4000]} for m in conversation],
                user_groups=groups, vector_store=get_vector_store(), schema_registry=get_schema_registry(),
                metadata_store=store, step_callback=step, session_headers=headers, agent_id=agent_id,
            )
        span.strategy = result.query_type or ("cache" if result.cached else "")
        span.cache_hit = bool(result.cached)

    if not for_open_webui:
        text, _ = await openwebui.plain_answer(result, groups, store)
        return [reply.chunk({"content": text})]
    parts = await openwebui.answer_parts(result.answer, result.citations, result.images, groups, store)
    if result.warnings:
        parts.append(openwebui.limitations(result.warnings))
    return [*map(_line, openwebui.source_events(result.citations)),
            *(reply.chunk({"content": part}) for part in parts), _status("Done", done=True)]


async def stream_answer(*, question: str, conversation: list[dict], groups: list[str], identity, headers,
                        model: str) -> AsyncIterator[str]:
    """Yield complete server-sent events. Closing the iterator stops the work."""
    reply = _Reply(model)
    for_open_webui = openwebui.is_open_webui(headers)
    loop = asyncio.get_running_loop()
    steps: asyncio.Queue[str | None] = asyncio.Queue()

    def step(name: str, detail=None) -> None:
        # Steps may be reported from worker threads.
        if name in STAGES:
            loop.call_soon_threadsafe(steps.put_nowait, STAGES[name])

    task = asyncio.create_task(_prepare(reply, step, question=question, conversation=conversation,
                                        groups=groups, identity=identity, headers=headers))
    _running.add(task)
    task.add_done_callback(_running.discard)
    task.add_done_callback(lambda _: steps.put_nowait(None))
    try:
        yield reply.start()
        if for_open_webui:
            yield _status("Reading your question")
        while True:
            try:
                stage = await asyncio.wait_for(steps.get(), KEEPALIVE_SECONDS)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if stage is None:
                break
            if for_open_webui:
                yield _status(stage)
        try:
            remaining = task.result()
        except Exception:
            logger.exception("A streamed answer failed")
            if for_open_webui:
                yield _status("Couldn't finish the answer", done=True)
            yield _line({"error": {"message": FAILED}})
            yield "data: [DONE]\n\n"
            return
        for line in remaining:
            yield line
        yield reply.end()
    finally:
        task.cancel(STOPPED)
