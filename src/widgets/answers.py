"""One question of a chat widget, answered step by step.

The answer is checked before anybody sees it, so it comes all at once. On the way, the person sees what is being done.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import AsyncIterator

from src.api import openwebui
from src.api.openwebui_stream import FAILED, STOPPED, said
from src.api.routes_ingest import get_metadata_store, get_schema_registry, get_vector_store
from src.audit.activity import query_activity_span
from src.citations import citation_file, citation_place, citation_url, linked_numbers
from src.config import settings
from src.figures.presentation import inline_images, replaced
from src.figures.service import image_bytes
from src.generation.llm_client import LLMOutputLimitError, stop_model_calls_on_cancel
from src.generation.rag_chain import agent_query_streamed
from src.retrieval.services import NotAvailable
from src.widgets import limits

logger = logging.getLogger(__name__)
KEEPALIVE_SECONDS = 15
VISITOR = "Visitor"
# Not everybody who asks here has documents.
_OWN_WORDS = {"classify.done": "Searching the documents"}
_SOURCE, _PICTURE = re.compile(r"\[(\d+)\]\(#source-\1\)"), re.compile(r"\n*!\[(?:\\.|[^\]\\\n])*\]\(picture-\d+\)")
_running: set[asyncio.Task] = set()  # The event loop doesn't keep a task alive by itself.


def _event(**data) -> str:
    return f"data: {json.dumps(data)}\n\n"


def history(sent: str) -> list[dict]:
    """The earlier messages as the browser kept them, without the links of Sauron's own page."""
    try:
        messages = json.loads(sent or "[]")
    except RecursionError:
        raise ValueError("This isn't a chat") from None
    if not isinstance(messages, list) or not all(isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str) for m in messages):
        raise ValueError("This isn't a chat")
    return [{"role": m["role"], "content": m["content"] if m["role"] == "user" else _SOURCE.sub(r"[\1]", _PICTURE.sub("", m["content"]))} for m in messages]


async def _pictures(result, groups, store) -> tuple[list[dict], list[str]]:
    """The diagrams this person may still see, and what the browser needs to show them."""
    placed, data = [], []
    for ref in result.images:
        try:
            raw, current = await image_bytes(ref["doc_id"], ref["figure_id"], groups, store, ref.get("variant", "preview"))
        except (OSError, ValueError):
            continue
        if not replaced(ref, current):
            placed.append({**ref, "stand_in": f"picture-{len(data)}"})
            data.append("data:image/png;base64," + base64.b64encode(raw).decode("ascii"))
    return placed, data


async def _answer(widget, person, question: str, conversation: list[dict], report) -> list[str]:
    """Wait for a turn, answer, and give back what is left to send."""
    store = get_metadata_store()
    async with limits.turn(widget.id, widget.at_once, settings.widget_longest_line, lambda number: report("line", number)):
        report("step", ("begin", "Reading your question"))

        def activity(name, detail=None) -> None:
            if text := _OWN_WORDS.get(name) or said(name, detail):
                report("step", (name, text))
        async with query_activity_span(source="widget", tool=widget.slug, username=person.name or VISITOR, user_groups=list(person.groups),
                                       query_text=question) as span:
            with stop_model_calls_on_cancel():
                result = await agent_query_streamed(
                    question=question, conversation=conversation, user_groups=person.groups, dataset_ids=list(widget.datasets),
                    vector_store=get_vector_store(), schema_registry=get_schema_registry(), metadata_store=store,
                    agent_id=f"widget {widget.slug}", activity=activity)
            span.strategy = result.query_type or ("cache" if result.cached else "")
            span.cache_hit = bool(result.cached)
    placed, pictures = await _pictures(result, person.groups, store)
    text = inline_images(openwebui.without_outside_media(result.answer), placed, url_field="stand_in")
    sources = [{"name": citation_file(c), "place": citation_place(c), "text": c.snippet, "link": citation_url(c)} for c in result.citations]
    return [_event(type="answer", text=linked_numbers(text, result.citations), sources=sources, notes=list(result.warnings)),
            *(_event(type="picture", number=number, data=data) for number, data in enumerate(pictures))]


async def stream(widget, person, question: str, conversation: list[dict]) -> AsyncIterator[str]:
    """Yield complete server-sent events. Closing the iterator stops the work."""
    loop = asyncio.get_running_loop()
    reports: asyncio.Queue[tuple | None] = asyncio.Queue()

    def report(kind: str, detail) -> None:
        loop.call_soon_threadsafe(reports.put_nowait, (kind, detail))  # It may come from a worker thread.

    task = asyncio.create_task(_answer(widget, person, question, conversation, report))
    _running.add(task)
    task.add_done_callback(_running.discard)
    # In the same way as the reports, so that it can't overtake them.
    task.add_done_callback(lambda _: loop.call_soon_threadsafe(reports.put_nowait, None))
    last = None
    try:
        while True:
            try:
                reported = await asyncio.wait_for(reports.get(), KEEPALIVE_SECONDS)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if reported is None:
                break
            if reported == last:
                continue
            last, (kind, detail) = reported, reported
            yield _event(type="line", number=detail) if kind == "line" else _event(type="step", key=detail[0], text=detail[1])
        try:
            remaining = task.result()
        except Exception as problem:
            if not isinstance(problem, limits.Full):
                logger.exception("A question of the chat widget %s failed", widget.slug)
            yield _event(type="error", text=openwebui.TOO_LONG if isinstance(problem, LLMOutputLimitError)
                         else str(problem) if isinstance(problem, (NotAvailable, limits.Full)) else FAILED)
            return
        for event in remaining:
            yield event
    finally:
        task.cancel(STOPPED)
