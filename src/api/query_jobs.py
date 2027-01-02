from __future__ import annotations
"""In-memory, TTL-bounded job queue for async external queries.

Mirrors src/ingestion/queue.py (bounded worker pool, step tracking) and
src/mcp/jobs.py (TTL eviction). In-memory only: a restart drops jobs and the
caller must resubmit (see the design spec).
"""
import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum

from src.audit.activity import query_activity_span
from src.generation.rag_chain import agent_query_streamed
from src.workers import Workers

logger = logging.getLogger(__name__)

# Agent-graph node names -> human-readable step labels shown to API callers.
STEP_LABELS = {
    "queued": "queued",
    "cache_check": "checking cache",
    "classify": "classifying question",
    "classify.hints": "reading available data tables",
    "classify.llm": "classifying question",
    "classify.strategy": "checking strategy memory",
    "classify.done": "classification complete",
    "retrieve": "retrieving documents",
    "enrich": "searching knowledge graph",
    "merge": "merging results",
    "synthesize": "synthesizing answer",
    "complete": "complete",
}


class QueryStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass
class QueryJob:
    token: str
    question: str
    username: str
    groups: list[str]
    skip_cache: bool = False
    conversation: list[dict] = field(default_factory=list)
    session_id: str | None = None
    agent_id: str | None = None
    status: QueryStatus = QueryStatus.QUEUED
    step: str = "queued"
    answer: str | None = None
    citations: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)
    cached: bool = False
    cached_query: str | None = None
    error: str | None = None
    steps: list = field(default_factory=list)      # timeline: [{"step": label, "at": elapsed_s}, ...]
    classification: dict | None = None             # classify node detail: query_type, reason, sub_tasks, strategy_memory
    created_at: float = field(default_factory=time.time)
    completed_at: float | None = None


_TERMINAL = (QueryStatus.COMPLETE, QueryStatus.FAILED)

# Generic, caller-facing message. The full exception is logged server-side; we do
# not return raw exception text to external callers (the sync /query path returns
# a generic 500 with no body, so the async path must not leak more than that).
_GENERIC_ERROR = "Query processing failed"


class QueueFullError(Exception):
    """Raised by enqueue when the queue is at capacity (mapped to HTTP 503)."""


class QueryJobQueue:
    def __init__(self, ttl_seconds: int | None = None, max_jobs: int | None = None,
                 job_timeout: int | None = None):
        self._own_ttl, self._own_max_jobs, self._job_timeout = ttl_seconds, max_jobs, job_timeout  # None: as set
        self._jobs: dict[str, QueryJob] = {}
        self._workers: Workers | None = None
        self._stores: tuple | None = None  # (vector_store, schema_registry, metadata_store)

    @property
    def _ttl(self) -> int:
        from src.config import settings
        return settings.async_query_ttl_seconds if self._own_ttl is None else self._own_ttl

    @property
    def _max_jobs(self) -> int:
        from src.config import settings
        return settings.max_async_query_jobs if self._own_max_jobs is None else self._own_max_jobs

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [
            t for t, j in self._jobs.items()
            if j.status in _TERMINAL and j.completed_at is not None
            and now - j.completed_at >= self._ttl
        ]
        for t in expired:
            del self._jobs[t]

    def enqueue(self, question: str, username: str, groups: list[str],
                skip_cache: bool = False, session_id: str | None = None,
                agent_id: str | None = None, conversation=None) -> str:
        self._evict_expired()
        # Cap total tracked jobs so an authenticated caller can't grow the queue
        # without bound (only terminal jobs are TTL-evicted; queued/processing are not).
        if len(self._jobs) >= self._max_jobs:
            raise QueueFullError(f"async query queue is full ({self._max_jobs} jobs)")
        token = str(uuid.uuid4())
        self._jobs[token] = QueryJob(
            token=token, question=question, username=username, groups=groups,
            skip_cache=skip_cache, session_id=session_id, agent_id=agent_id, conversation=conversation or [],
        )
        if self._workers is not None:
            self._workers.queue.put_nowait(token)
        return token

    def get_job(self, token: str) -> QueryJob | None:
        self._evict_expired()
        return self._jobs.get(token)

    def update_step(self, token: str, node_name: str, detail: dict | None = None) -> None:
        """Update a job's current step label and append it to the step timeline.
        ``detail`` carries structured node output; a classification detail
        ({"kind": "classification", "data": {...}}) is stored on the job."""
        job = self._jobs.get(token)
        if job:
            job.status = QueryStatus.PROCESSING
            label = STEP_LABELS.get(node_name, node_name)
            job.step = label
            job.steps.append({"step": label, "at": round(time.time() - job.created_at, 2)})
            if detail and detail.get("kind") == "classification":
                job.classification = detail.get("data")

    def complete(self, token: str, answer: str, citations: list[dict], cached: bool, cached_query: str | None) -> None:
        job = self._jobs.get(token)
        if job:
            job.status = QueryStatus.COMPLETE
            job.step = STEP_LABELS["complete"]
            job.answer = answer
            job.citations = citations
            job.cached = cached
            job.cached_query = cached_query
            job.completed_at = time.time()

    def fail(self, token: str, error: str) -> None:
        job = self._jobs.get(token)
        if job:
            job.status = QueryStatus.FAILED
            job.error = error
            job.completed_at = time.time()

    max_parallel: int | None = None  # None: as set

    async def start_worker(self, vector_store, schema_registry, metadata_store) -> None:
        """Start the bounded worker pool (idempotent)."""
        if self._workers is not None:
            return
        self._stores = (vector_store, schema_registry, metadata_store)
        self._workers = Workers(asyncio.Queue(), self._work)
        # Re-queue jobs enqueued before the worker started.
        for token, job in self._jobs.items():
            if job.status == QueryStatus.QUEUED:
                self._workers.queue.put_nowait(token)
        self.fit()

    def fit(self) -> None:
        """Run as many jobs side by side as the settings say now."""
        from src.config import settings
        if self._workers is not None:
            self._workers.fit(self.max_parallel or settings.max_parallel_async_query)

    async def stop_worker(self) -> None:
        if self._workers is not None:
            await self._workers.stop()
            self._workers = None

    async def _work(self, token: str) -> None:
        import traceback
        job = self._jobs.get(token)
        if job is not None:
            from src.config import settings
            timeout = self._job_timeout if self._job_timeout is not None else settings.answer_time_limit
            try:
                vector_store, schema_registry, metadata_store = self._stores
                job.status = QueryStatus.PROCESSING
                async with query_activity_span(source="rest", tool="query_async", username=job.username,
                                               user_groups=job.groups, query_text=job.question) as span:
                    # Cap each job so a wedged query (e.g. a hung vLLM call) can't hold
                    # a worker slot forever. The ceiling is generous — this mode exists
                    # for long queries — and only catches genuinely stuck work.
                    result = await asyncio.wait_for(
                        agent_query_streamed(
                            question=job.question, user_groups=job.groups,
                            vector_store=vector_store, schema_registry=schema_registry,
                            metadata_store=metadata_store,
                            step_callback=lambda node, detail=None, _t=token: self.update_step(_t, node, detail),
                            skip_cache=job.skip_cache, conversation=job.conversation,
                            session_id=job.session_id, agent_id=job.agent_id,
                        ),
                        timeout=timeout,
                    )
                    span.cache_hit = bool(result.cached)
                    span.strategy = result.query_type or str((job.classification or {}).get("query_type") or "")
                    citation_dicts = [c.model_dump() for c in result.citations]
                    job.warnings = result.warnings
                    job.images = result.images
                    self.complete(token, answer=result.answer, citations=citation_dicts,
                                  cached=result.cached, cached_query=result.cached_query)
            except asyncio.TimeoutError:
                logger.error(f"Async query {token} timed out after {timeout}s")
                self.fail(token, "Query timed out")
            except Exception as e:
                # Log the full detail server-side; return only a generic message.
                logger.error(f"Async query {token} failed: {e}\n{traceback.format_exc()}")
                self.fail(token, _GENERIC_ERROR)


# Singleton
query_queue = QueryJobQueue()
