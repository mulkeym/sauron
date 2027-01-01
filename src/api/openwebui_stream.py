"""Stream an answer to a chat app, showing progress while it is prepared.

Sauron checks an answer before sending it, so the answer arrives all at once at
the end. That can take minutes. On the way, Open WebUI is told what is happening
and can show the draft in its "Thinking" section, apart from the answer. Other
apps only see their connection kept open.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator

from src.agent.followup import Asked
from src.api import openwebui
from src.api.openwebui_draft import NOTICE, Draft, safe
from src.api.routes_ingest import get_metadata_store, get_schema_registry, get_vector_store
from src.branding import branded
from src.config import settings
from src.generation.llm_client import LLMOutputLimitError, llm_session, stop_model_calls_on_cancel
from src.generation.rag_chain import agent_query_streamed
from src.retrieval.services import NotAvailable

logger = logging.getLogger(__name__)

HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
KEEPALIVE_SECONDS = 15
FAILED = "Sauron couldn't answer that. Please try again."
STOPPED = "Stopped before the answer was finished"

# Open WebUI keeps every status it is sent, so long reading is reported now and then.
READING_SECONDS = 5
FILES_NAMED = 5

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


def _count(number: int, thing: str) -> str:
    return f"{number:,} {thing}" + ("" if number == 1 else "s")


def _understood(typed: str, asked: Asked) -> str:
    """What a message in a running chat was taken to mean, if that is more than what it says."""
    if not asked.stands_alone:
        return "Searching for this message together with your earlier questions.\n\n"
    return "".join(f"{label}: {text}\n\n" for label, text in (
        ("Understood as", asked.question if asked.question != typed else ""), ("Form of the answer", asked.form),
        ("Columns of the earlier table", ", ".join(asked.columns)), ("What you said about your situation", asked.situation)) if text)


def said(name: str, detail: dict | None) -> str:
    """What a person who waits is told about something Sauron reports. Empty if it is nothing for them."""
    detail = detail or {}
    if name == "understood":
        asked = detail["asked"]
        return f"Understood as: {asked.question}" if asked.stands_alone and asked.question != detail["typed"] else ""
    if name == "classify.done":
        return "Searching your documents"
    if name == "checked":
        return f"Checked {_count(detail['checked'], 'passage')}, {detail['useful']:,} {'fits' if detail['useful'] == 1 else 'fit'} your question"
    if name == "reading":
        return "Summarizing what was found" + (f", {detail['done']} of {detail['total']} parts done" if detail["done"] else "")
    if name == "found":
        documents = len(detail["documents"])
        found = f"Found {_count(detail['passages'], 'passage')} in {_count(documents, 'document')}. " if documents else ""
        return found + "Working out the answer"
    if name == "draft":
        return "Writing a draft" if detail["text"] else ""
    if name == "checking":
        return "Checking quotes and sources"
    if name == "rewriting":
        return ("Some quotes didn't match the documents. " if detail["reason"] == "unsupported_quote" else "") + "Writing it again"
    return ""


class _Progress:
    """What Open WebUI shows for each thing Sauron reports."""
    def __init__(self, reply: _Reply):
        self.reply, self.draft = reply, Draft()
        self.writing = self.noticed = False
        self.reading_shown = float("-inf")

    def _note(self, text: str) -> list[str]:
        """Text for the "Thinking" section, which Open WebUI closes when the answer starts."""
        return [self.reply.chunk({"reasoning_content": text})] if text else []

    def _draft_note(self, text: str) -> list[str]:
        if not text or not settings.openwebui_show_draft:
            return []
        notice, self.noticed = "" if self.noticed else branded(NOTICE), True
        return self._note(notice + text)

    def lines(self, name: str, detail: dict | None) -> list[str]:
        detail = detail or {}
        if name == "understood":
            return self._note(safe(_understood(**detail)))
        if name == "reading":
            now = time.monotonic()
            if now - self.reading_shown < READING_SECONDS:
                return []
            self.reading_shown = now
        if name == "found" and (names := detail["documents"]):
            listed = ", ".join(names[:FILES_NAMED])
            if len(names) > FILES_NAMED:
                listed += f" and {len(names) - FILES_NAMED} more"
            return [_status(said(name, detail)), *self._note(safe(f"Using {_count(detail['passages'], 'passage')} from {listed}.") + "\n\n")]
        if name == "draft":
            text = self.draft.feed(detail["text"])
            if detail["text"] is None:
                self.writing = False
                return self._draft_note(text)
            started, self.writing = bool(text) and not self.writing, self.writing or bool(text)
            return [*([_status(said(name, detail))] if started else []), *self._draft_note(text)]
        if name == "checking":
            return [*self._draft_note(self.draft.end()), _status(said(name, detail))]
        return [_status(text)] if (text := said(name, detail)) else []


async def stream_text(model: str, text: str) -> AsyncIterator[str]:
    """Stream text that is already complete."""
    reply = _Reply(model)
    yield reply.start()
    yield reply.chunk({"content": text})
    yield reply.end()


async def _prepare(reply: _Reply, report, *, question, conversation, groups, identity, headers) -> list[str]:
    """Answer the question and return everything left to send."""
    from src.audit.activity import query_activity_span
    agent_id = identity.agent_id or identity.username
    for_open_webui = openwebui.is_open_webui(headers)
    store = get_metadata_store()
    async with query_activity_span(source="openai", tool="chat.completions", username=identity.username,
                                   user_groups=list(groups), query_text=question) as span:
        with stop_model_calls_on_cancel():
            result = await agent_query_streamed(
                question=question, conversation=conversation,
                user_groups=groups, vector_store=get_vector_store(), schema_registry=get_schema_registry(),
                metadata_store=store, step_callback=report, session_headers=headers, agent_id=agent_id,
                activity=report if for_open_webui else None,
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
    reports: asyncio.Queue[tuple | None] = asyncio.Queue()
    progress = _Progress(reply)

    def report(name: str, detail=None) -> None:
        # Reports may come from worker threads.
        loop.call_soon_threadsafe(reports.put_nowait, (name, detail))

    task = asyncio.create_task(_prepare(reply, report, question=question, conversation=conversation,
                                        groups=groups, identity=identity, headers=headers))
    _running.add(task)
    task.add_done_callback(_running.discard)
    task.add_done_callback(lambda _: reports.put_nowait(None))
    try:
        yield reply.start()
        if for_open_webui:
            yield _status("Reading your question")
        while True:
            try:
                reported = await asyncio.wait_for(reports.get(), KEEPALIVE_SECONDS)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if reported is None:
                break
            if for_open_webui:
                for line in progress.lines(*reported):
                    yield line
        try:
            remaining = task.result()
        except Exception as exc:
            logger.exception("A streamed answer failed")
            if for_open_webui:
                yield _status("Couldn't finish the answer", done=True)
            message = openwebui.TOO_LONG if isinstance(exc, LLMOutputLimitError) else str(exc) if isinstance(exc, NotAvailable) else branded(FAILED)
            yield _line({"error": {"message": message}})
            yield "data: [DONE]\n\n"
            return
        for line in remaining:
            yield line
        yield reply.end()
    finally:
        task.cancel(STOPPED)
