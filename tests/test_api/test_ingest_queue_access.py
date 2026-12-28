"""The upload queue names a file only to people who may know about it."""
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import update

from src.auth.jwt import create_token
from src.db.metadata import MetadataStore
from src.db.models import Dataset
from src.ingestion.queue import IngestQueue, IngestStep
from src.main import create_app

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def uploads(tmp_path, monkeypatch):
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/metadata.db")
    await store.init()
    queue = IngestQueue()
    monkeypatch.setattr("src.ingestion.queue.ingest_queue", queue)
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: store)

    class Uploads:
        def __init__(self): self.store, self.queue = store, queue

        def add(self, name, groups, by="someone", **kwargs):
            return queue.get_job(queue.enqueue(name, "", groups, by, **kwargs))

        async def loaded(self, job, groups, **kwargs):
            """The job is done, and its document is shared with ``groups`` now."""
            await store.add_document(f"doc-{job.job_id}", job.filename, "pdf", groups, 1, job.uploaded_by, **kwargs)
            queue.complete_job(job.job_id, f"doc-{job.job_id}", 1)

        async def change(self, dataset, **values):
            async with store.session_factory() as session:
                await session.execute(update(Dataset).where(Dataset.id == dataset.id).values(**values))
                await session.commit()

        async def get(self, path, *groups, name="reader"):
            headers = {"X-API-Key": "test-key-1", "Authorization": f"Bearer {create_token(name, list(groups))}"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://localhost") as c:
                return await c.get(f"/api/v1/ingest/{path}", headers=headers)

        async def seen(self, *groups, name="reader"):
            """The names in the list. The status of each job has to agree with it."""
            listed = {j["job_id"]: j["filename"] for j in (await self.get("queue", *groups, name=name)).json()}
            for job in queue.list_jobs():
                status = (await self.get(f"status/{job.job_id}", *groups, name=name)).json()
                assert status.get("filename") == listed.get(job.job_id)
            return set(listed.values())
    yield Uploads()
    await store.engine.dispose()


async def test_only_the_uploader_and_its_groups_see_an_upload(uploads):
    uploads.add("plan.pdf", ["finance"], by="ana")
    assert await uploads.seen("engineering") == set()
    assert await uploads.seen("finance") == {"plan.pdf"}
    assert await uploads.seen("engineering", name="ana") == {"plan.pdf"}
    assert await uploads.seen("ALL") == {"plan.pdf"}


async def test_a_hidden_upload_answers_like_one_that_does_not_exist(uploads):
    job = uploads.add("plan.pdf", ["finance"])
    hidden, missing = await uploads.get(f"status/{job.job_id}", "engineering"), await uploads.get("status/nothing", "engineering")
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json())


async def test_the_queue_needs_a_signed_in_person(uploads):
    job = uploads.add("plan.pdf", ["finance"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://localhost") as c:
        for path in ("queue", f"status/{job.job_id}"):
            response = await c.get(f"/api/v1/ingest/{path}", headers={"X-API-Key": "test-key-1"})
            assert response.status_code == 401 and "plan" not in response.text


async def test_a_loaded_document_is_named_to_those_who_can_use_it_now(uploads):
    job = uploads.add("plan.pdf", ["finance"])
    await uploads.loaded(job, ["engineering"])
    assert await uploads.seen("finance") == set()
    assert await uploads.seen("engineering") == {"plan.pdf"}


async def test_a_deleted_document_is_named_only_to_its_uploader(uploads):
    job = uploads.add("plan.pdf", ["finance"], by="ana")
    uploads.queue.complete_job(job.job_id, "gone", 1)
    assert await uploads.seen("finance") == set()
    assert await uploads.seen("engineering", name="ana") == {"plan.pdf"}


async def test_an_upload_that_is_loading_follows_its_dataset(uploads):
    dataset = await uploads.store.add_dataset("WAN", "", default_acl_groups=["ops"])
    follows = uploads.add("follows.pdf", ["ops"], dataset_id=dataset.id, inherited_groups=["ops"])
    uploads.add("own.pdf", ["ops"], dataset_id=dataset.id)
    follows.doc_id, follows.step = "not-stored-yet", IngestStep.STORING
    await uploads.change(dataset, default_acl_groups=["lab"])
    assert await uploads.seen("ops") == {"own.pdf"}
    assert await uploads.seen("lab") == {"follows.pdf"}


async def test_a_dataset_that_is_off_hides_its_uploads(uploads):
    dataset = await uploads.store.add_dataset("WAN", "", default_acl_groups=["ops"])
    uploads.add("loading.pdf", ["ops"], by="ana", dataset_id=dataset.id, inherited_groups=["ops"])
    await uploads.loaded(uploads.add("loaded.pdf", ["ops"], dataset_id=dataset.id), ["ops"], dataset_id=dataset.id)
    assert await uploads.seen("ops") == {"loading.pdf", "loaded.pdf"}
    await uploads.change(dataset, active=False)
    assert await uploads.seen("ops") == await uploads.seen("ALL") == set()
    assert await uploads.seen("other", name="ana") == {"loading.pdf"}
