from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from src.audit import answers

logger = logging.getLogger(__name__)

# Tools for agents that answer a question. The others look something up.
ANSWERING_TOOLS = {"ask", "summarize_topic", "compare"}
_running: set[QueryActivitySpan] = set()


def answers_a_question(source: str, tool: str) -> bool:
    return source != "mcp" or tool in ANSWERING_TOOLS


def running_questions() -> list[float]:
    """For how many seconds each question that is being answered has been going, longest first."""
    now = time.monotonic()
    return sorted((now - span.record.started for span in _running if answers_a_question(span.source, span.tool)), reverse=True)


SOURCE_LABELS = {
    "mcp": "MCP",
    "rest": "REST",
    "openai": "OpenAI",
    "playground": "Playground",
    "widget": "Chat widget",
}


async def record_query_activity(
    *,
    source: str,
    tool: str,
    username: str = "",
    user_groups: list | None = None,
    query_text: str = "",
    strategy: str = "",
    duration_seconds: float = 0.0,
    status: str = "ok",
    cache_hit: bool = False,
    error: str = "",
    record: answers.Record | None = None,
    store=None,
) -> None:
    try:
        if store is None:
            from src.api.routes_ingest import get_metadata_store
            store = get_metadata_store()
        await store.add_query_activity(
            source=source,
            tool=tool,
            username=username,
            user_groups=user_groups,
            query_text=query_text,
            strategy=strategy,
            duration_seconds=duration_seconds,
            status=status,
            cache_hit=cache_hit,
            error=error,
            **({"result": record.result, "reason": record.reason, "steps": record.steps, "sources": record.sources,
                "notes": record.notes, "pictures": record.pictures} if record else {}),
        )
    except Exception as exc:
        logger.warning("Failed to record query activity: %s", exc)


@dataclass(eq=False)
class QueryActivitySpan:
    """Follows one question or tool call from start to end, and then records it."""
    source: str
    tool: str
    username: str = ""
    user_groups: list = field(default_factory=list)
    query_text: str = ""
    strategy: str = ""
    cache_hit: bool = False
    status: str = "ok"
    error: str = ""
    store: object | None = None
    record: answers.Record = field(default_factory=answers.Record)

    async def __aenter__(self) -> QueryActivitySpan:
        self.record = answers.Record()
        self._outer = answers._current.set(self.record)
        _running.add(self)
        return self

    def failed(self, error: BaseException) -> None:
        self.status, self.error = "error", (str(error) or type(error).__name__)[:200]
        self.record.failed(error)

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        _running.discard(self)
        answers._current.reset(self._outer)
        if exc is not None:
            self.failed(exc)
        elif self.status == "error" and self.record.result != answers.FAILED:
            self.record.result, self.record.reason = answers.FAILED, "internal"
        duration = self.record.close()
        await record_query_activity(
            source=self.source,
            tool=self.tool,
            username=self.username,
            user_groups=self.user_groups,
            query_text=self.query_text,
            strategy=self.strategy,
            duration_seconds=round(duration, 2),
            status=self.status,
            cache_hit=self.cache_hit,
            error=self.error,
            record=self.record,
            store=self.store,
        )
        return False


async def forget_old_questions(store) -> None:
    """Delete old questions and sign-ins now and every hour, for as long as the server runs."""
    from src.config import settings
    from src.knowledge import graph_rag
    from src.retrieval import query_cache
    from src.sso import store as sso
    from src.widgets import limits
    graph_is_clean = False
    while True:
        try:
            if gone := await store.forget_questions(settings.question_history_days):
                logger.info("Deleted %s questions older than %s days", gone, settings.question_history_days)
        except Exception:
            logger.warning("Old questions could not be deleted; trying again in an hour", exc_info=True)
        try:
            if not graph_is_clean and (gone := await graph_rag.forget_questions()):
                logger.info("Deleted the wording of %s questions from the knowledge graph", gone)
            graph_is_clean = True
        except Exception:
            logger.warning("Questions in the knowledge graph could not be deleted; trying again in an hour", exc_info=True)
        try:
            await asyncio.to_thread(query_cache.forget_old)
        except Exception:
            logger.warning("Old saved answers could not be deleted; trying again in an hour", exc_info=True)
        try:
            await sso.forget_events(store, settings.access_log_days)
        except Exception:
            logger.warning("Old sign-ins could not be deleted from the audit log; trying again in an hour", exc_info=True)
        try:
            await limits.forget(store)
        except Exception:
            logger.warning("Old counts of chat widgets could not be deleted; trying again in an hour", exc_info=True)
        await asyncio.sleep(3600)


def query_activity_span(
    *,
    source: str,
    tool: str,
    username: str = "",
    user_groups: list | None = None,
    query_text: str = "",
    store=None,
) -> QueryActivitySpan:
    return QueryActivitySpan(
        source=source,
        tool=tool,
        username=username,
        user_groups=list(user_groups or []),
        query_text=query_text,
        store=store,
    )


def apply_result_to_span(span: QueryActivitySpan, result, *, default_strategy: str = "") -> None:
    if default_strategy and not span.strategy:
        span.strategy = default_strategy
    if not isinstance(result, dict):
        return
    err = result.get("error")
    if err:
        span.status = "error"
        span.error = str(err)[:200]
    if result.get("query_type"):
        span.strategy = str(result["query_type"])
    if result.get("cached"):
        span.cache_hit = True
        if not span.strategy:
            span.strategy = "cache"


def format_activity_row(row) -> dict:
    created = getattr(row, "created_at", None)
    when = created.strftime("%m-%d %H:%M") if created is not None else "—"
    source = getattr(row, "source", "")
    tool = getattr(row, "tool", "")
    label = SOURCE_LABELS.get(source, source or "—")
    groups = [str(g) for g in (getattr(row, "user_groups", None) or []) if g]
    if not groups:
        groups_s = "—"
    elif len(groups) <= 3:
        groups_s = ", ".join(groups)
    else:
        groups_s = ", ".join(groups[:3]) + f", +{len(groups) - 3}"
    question = (getattr(row, "query_text", None) or "").strip()
    if not question:
        question_s = "—"
    elif len(question) <= 80:
        question_s = question
    else:
        question_s = question[:80] + "..."
    status = getattr(row, "status", "ok") or "ok"
    if status == "ok" and getattr(row, "cache_hit", False):
        status = "cache"
    return {
        "when": when,
        "type": f"{label} · {tool}",
        "strategy": getattr(row, "strategy", "") or "—",
        "username": getattr(row, "username", "") or "—",
        "groups": groups_s,
        "question": question_s,
        "duration": f"{float(getattr(row, 'duration_seconds', 0) or 0):.1f}s",
        "status": status,
    }
