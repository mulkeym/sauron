import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from src.admin import system_state
from src.db.metadata import MetadataStore
from src.db.models import DocumentRecord, QueryActivity
from src.ingestion.queue import IngestJob, IngestStep


@pytest_asyncio.fixture
async def store(monkeypatch):
    s = MetadataStore("sqlite+aiosqlite:///:memory:")
    await s.init()
    monkeypatch.setattr(system_state.model_health, "state", AsyncMock(return_value={"working": True, "since": None, "last_answer": None}))
    monkeypatch.setattr(system_state, "running_questions", lambda: [])
    monkeypatch.setattr(system_state.ingest_queue, "_jobs", {})

    async def add(*rows):
        async with s.session_factory() as session:
            session.add_all(rows)
            await session.commit()
    s.add = add
    return s


async def tile(store, name):
    return next(t for t in (await system_state.right_now(store))["tiles"] if t["name"] == name)


@pytest.mark.asyncio
async def test_an_idle_new_server(store):
    assert (await tile(store, "Model server"))["value"] == "Working"
    questions, files = await tile(store, "Questions"), await tile(store, "Files")
    assert (questions["value"], questions["note"]) == ("None running", "None asked yet")
    assert (files["value"], files["note"]) == ("None waiting", "No files yet")


@pytest.mark.asyncio
async def test_a_model_server_that_does_not_answer_is_the_first_thing_said(store, monkeypatch):
    since = time.time() - 840
    monkeypatch.setattr(system_state.model_health, "state", AsyncMock(
        return_value={"working": False, "since": since, "last_answer": since - 60}))
    now = await system_state.right_now(store)
    assert now["tiles"][0]["value"] == "Not answering" and now["tiles"][0]["tone"] == "bad"
    assert now["alert"]["last_answer"] == datetime.fromtimestamp(since - 60, timezone.utc).isoformat()


@pytest.mark.asyncio
async def test_a_first_check_that_has_not_ended(store, monkeypatch):
    monkeypatch.setattr(system_state.model_health, "state", AsyncMock(return_value={"working": None, "since": None, "last_answer": None}))
    assert (await tile(store, "Model server"))["value"] == "Being checked"
    assert (await system_state.right_now(store))["alert"] is None


@pytest.mark.asyncio
async def test_running_and_last_questions(store, monkeypatch):
    at = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    await store.add(QueryActivity(source="openai", tool="chat.completions", created_at=at),
                    QueryActivity(source="mcp", tool="list_sources", created_at=at + timedelta(hours=1)))
    questions = await tile(store, "Questions")
    assert (questions["note"], questions["at"]) == ("Last one", at.isoformat())
    monkeypatch.setattr(system_state, "running_questions", lambda: [72.4, 3.0])
    questions = await tile(store, "Questions")
    assert (questions["value"], questions["note"]) == ("2 being answered", "Longest for 1 min 12 s")
    monkeypatch.setattr(system_state, "running_questions", lambda: [3.4])
    assert (await tile(store, "Questions"))["note"] == "For 3.4 s"


def job(step, **about):
    return IngestJob(job_id=str(id(object())), filename="Address plan.xlsx", file_path="", acl_groups=[], uploaded_by="", step=step, **about)


@pytest.mark.asyncio
async def test_files_waiting_and_read(store, monkeypatch):
    await store.add(DocumentRecord(doc_id="a", filename="a.pdf", doc_type="pdf", acl_groups=[], uploaded_by="", chunk_count=12),
                    DocumentRecord(doc_id="b", filename="b.pdf", doc_type="pdf", acl_groups=[], uploaded_by="", chunk_count=1200))
    files = await tile(store, "Files")
    assert (files["value"], files["note"]) == ("None waiting", "2 files, 1,212 passages")
    jobs = [job(IngestStep.EMBEDDING, taken=True), job(IngestStep.QUEUED), job(IngestStep.QUEUED), job(IngestStep.COMPLETE)]
    monkeypatch.setattr(system_state.ingest_queue, "_jobs", {str(n): j for n, j in enumerate(jobs)})
    assert (await tile(store, "Files"))["value"] == "1 being read, 2 waiting"
    jobs.append(job(IngestStep.FAILED))
    monkeypatch.setattr(system_state.ingest_queue, "_jobs", {"x": jobs[-1]})
    files = await tile(store, "Files")
    assert (files["note"], files["tone"], files["link"]) == ("1 could not be read", "warn", "/admin/queue")


GB = 1024 ** 3


def test_memory_is_that_of_the_container_if_it_has_a_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(system_state, "CGROUP", tmp_path)
    monkeypatch.setattr(system_state, "MEMINFO", tmp_path / "meminfo")
    assert system_state.memory() is None
    (tmp_path / "meminfo").write_text("MemTotal:       8388608 kB\nMemFree: 1 kB\nMemAvailable:    6291456 kB\n")
    assert system_state.memory() == (2 * GB, 8 * GB)
    (tmp_path / "memory.max").write_text("max\n")
    assert system_state.memory() == (2 * GB, 8 * GB)
    (tmp_path / "memory.max").write_text(f"{4 * GB}\n")
    (tmp_path / "memory.current").write_text(f"{3 * GB}\n")
    (tmp_path / "memory.stat").write_text(f"anon 5\ninactive_file {GB}\n")
    assert system_state.memory() == (2 * GB, 4 * GB)


@pytest.mark.asyncio
async def test_memory_and_disk_warn_before_they_run_out(store, monkeypatch):
    monkeypatch.setattr(system_state, "memory", lambda: (1.9 * GB, 8.9 * GB))
    monkeypatch.setattr(system_state.shutil, "disk_usage", lambda _: SimpleNamespace(total=40 * GB, used=33.8 * GB, free=6.2 * GB))
    memory, disk = await tile(store, "Memory"), await tile(store, "Disk")
    assert (memory["value"], memory["share"], memory["tone"]) == ("1.9 of 8.9 GB", 21, "")
    assert (disk["value"], disk["share"], disk["tone"]) == ("6.2 GB free", 84, "")
    monkeypatch.setattr(system_state, "memory", lambda: (8.4 * GB, 8.9 * GB))
    monkeypatch.setattr(system_state.shutil, "disk_usage", lambda _: SimpleNamespace(total=40 * GB, used=37 * GB, free=3 * GB))
    assert (await tile(store, "Memory"))["tone"] == (await tile(store, "Disk"))["tone"] == "warn"


@pytest.mark.asyncio
async def test_readings_that_do_not_exist_are_left_out(store, monkeypatch):
    def broken(_):
        raise OSError
    monkeypatch.setattr(system_state, "memory", lambda: None)
    monkeypatch.setattr(system_state.shutil, "disk_usage", broken)
    assert [t["name"] for t in (await system_state.right_now(store))["tiles"]] == ["Model server", "Questions", "Files"]


@pytest.fixture
def outside(monkeypatch):
    from src.config import settings
    from src.retrieval import index_model, services
    services.forget()
    index_model.reset()
    for name, value in {"embedding_mode": "api", "rerank_mode": "api", "rerank_api_url": "http://ranks/v1"}.items():
        monkeypatch.setattr(settings, name, value)
    yield services
    services.forget()
    index_model.reset()


@pytest.mark.asyncio
async def test_outside_services_are_shown_only_if_they_are_used(store, outside, monkeypatch):
    from src.config import settings
    outside.worked(outside.EMBEDDING)
    assert (await tile(store, "Embedding service"))["value"] == "Working"
    assert (await tile(store, "Reranking service"))["value"] == "Not used yet"
    monkeypatch.setattr(settings, "embedding_mode", "local")
    monkeypatch.setattr(settings, "rerank_mode", "local")
    assert not {"Embedding service", "Reranking service"} & {t["name"] for t in (await system_state.right_now(store))["tiles"]}


@pytest.mark.asyncio
async def test_a_failing_service_says_what_that_means(store, outside):
    outside.failed(outside.EMBEDDING, RuntimeError("off"))
    outside.failed(outside.RERANKER, RuntimeError("off"))
    embedding, reranking = await tile(store, "Embedding service"), await tile(store, "Reranking service")
    assert (embedding["value"], embedding["tone"]) == ("Not answering", "bad") and embedding["at"]
    assert (reranking["note"], reranking["tone"]) == ("The built-in one is used since", "warn")


@pytest.mark.asyncio
async def test_the_progress_of_new_vectors_is_shown(store, outside):
    from src.retrieval import index_model
    index_model._set(state=index_model.COMPUTING, done=500, total=2000)
    found = await tile(store, "Preparing the documents")
    assert (found["value"], found["share"]) == ("500 of 2,000", 25)
