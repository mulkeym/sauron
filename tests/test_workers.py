"""How many jobs run side by side follows the settings, also while jobs are running and waiting."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from src.api.query_jobs import QueryJobQueue, QueryStatus
from src.config import settings
from src.generation.rag_chain import RAGResponse
from src.ingestion.queue import IngestQueue, IngestStep
from src.retrieval import index_model


async def until(true, seconds=3):
    for _ in range(int(seconds / .01)):
        if true():
            return
        await asyncio.sleep(.01)
    raise AssertionError("it didn't happen in time")


class Questions:
    """Questions that programs send in the background."""
    setting = "max_parallel_async_query"

    def __init__(self):
        self.queue, self.running, self.go_on, self.most = QueryJobQueue(), 0, asyncio.Event(), 0

    async def work(self, *a, **k):
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await self.go_on.wait()
        finally:
            self.running -= 1
        return RAGResponse(answer="x", citations=[])

    async def start(self):
        await self.queue.start_worker(MagicMock(), MagicMock(), MagicMock())

    def add(self, number):
        self.jobs = [self.queue.enqueue(question=f"q{i}", username="m", groups=[]) for i in range(number)]

    def done(self):
        return sum(self.queue.get_job(j).status == QueryStatus.COMPLETE for j in self.jobs)


class Files(Questions):
    """Files that are read."""
    setting = "max_parallel_ingestion"

    def __init__(self):
        super().__init__()
        self.queue = IngestQueue()

    async def work(self, job, *stores):
        await super().work()
        job.step = IngestStep.COMPLETE

    async def start(self):
        await self.queue.start_worker(MagicMock(), AsyncMock())

    def add(self, number):
        self.jobs = [self.queue.enqueue_graph_rebuild(SimpleNamespace(doc_id=f"d{i}", filename=f"{i}.pdf", acl_groups=[], dataset_id=1, chunk_count=3), "m")
                     for i in range(number)]

    def done(self):
        return sum(self.queue.get_job(j).step == IngestStep.COMPLETE for j in self.jobs)


@pytest_asyncio.fixture(params=[Questions, Files])
async def line(request, monkeypatch):
    index_model.reset()
    it = request.param()
    monkeypatch.setattr(settings, it.setting, 1)
    with patch("src.api.query_jobs.agent_query_streamed", side_effect=it.work), patch.object(IngestQueue, "_process_job", side_effect=it.work):
        yield it
        await it.queue.stop_worker()


@pytest.mark.asyncio
async def test_more_jobs_start_at_once_when_the_setting_is_raised(line, monkeypatch):
    await line.start()
    line.add(5)
    await until(lambda: line.running == 1)
    monkeypatch.setattr(settings, line.setting, 3)
    line.queue.fit()
    await until(lambda: line.running == 3)
    await asyncio.sleep(.05)
    assert line.most == 3
    line.go_on.set()
    await until(lambda: line.done() == 5)


@pytest.mark.asyncio
async def test_fewer_jobs_run_after_the_ones_that_have_begun(line, monkeypatch):
    monkeypatch.setattr(settings, line.setting, 3)
    await line.start()
    line.add(3)
    await until(lambda: line.running == 3)
    monkeypatch.setattr(settings, line.setting, 1)
    line.queue.fit()
    await asyncio.sleep(.05)
    assert line.running == 3, "what has begun is not broken off"
    line.go_on.set()
    await until(lambda: line.done() == 3)
    line.go_on, line.most = asyncio.Event(), 0
    line.add(3)
    await until(lambda: line.running == 1)
    await asyncio.sleep(.05)
    assert line.most == 1
    line.go_on.set()
    await until(lambda: line.done() == 3)


@pytest.mark.asyncio
async def test_workers_that_wait_for_work_leave_too(line, monkeypatch):
    monkeypatch.setattr(settings, line.setting, 4)
    await line.start()
    await asyncio.sleep(.02)
    monkeypatch.setattr(settings, line.setting, 2)
    line.queue.fit()
    line.add(4)  # at once, so that a job can't get lost with a worker that is leaving
    await until(lambda: line.running == 2)
    await asyncio.sleep(.05)
    assert line.most == 2
    line.go_on.set()
    await until(lambda: line.done() == 4)


@pytest.mark.asyncio
async def test_a_change_before_the_first_job_needs_nothing(line, monkeypatch):
    line.queue.fit()
    monkeypatch.setattr(settings, line.setting, 2)
    line.queue.fit()
    await line.start()
    line.add(3)
    await until(lambda: line.running == 2)
    line.go_on.set()
    await until(lambda: line.done() == 3)


def test_the_limits_for_questions_in_the_background_count_at_once(monkeypatch):
    queue = QueryJobQueue()
    monkeypatch.setattr(settings, "max_async_query_jobs", 1)
    first = queue.enqueue(question="a", username="m", groups=[])
    with pytest.raises(Exception, match="full"):
        queue.enqueue(question="b", username="m", groups=[])
    monkeypatch.setattr(settings, "max_async_query_jobs", 2)
    queue.enqueue(question="b", username="m", groups=[])
    queue.complete(first, "x", [], False, None)
    assert queue.get_job(first)
    monkeypatch.setattr(settings, "async_query_ttl_seconds", 0)
    assert queue.get_job(first) is None
