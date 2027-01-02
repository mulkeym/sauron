"""Uploading and deleting through the programming interface takes a managing and a reading group."""
import httpx
import pytest
import pytest_asyncio

from src.auth.jwt import create_token
from src.ingestion.queue import IngestQueue
from src.main import create_app
from tests.test_admin.test_dataset_access import library  # noqa: F401

pytestmark = pytest.mark.asyncio
FILE = {"file": ("notes.txt", b"Two uplinks for every branch.", "text/plain")}
MANAGER, READER, NO_READER = ["ops", "wan-owners"], ["ops"], ["wan-owners"]


@pytest_asyncio.fixture
async def service(library, monkeypatch):  # noqa: F811
    """The real application over real storage. Uploads wait in the queue; nothing reads them."""
    from src.api import routes_ingest
    library.queue, library.read = IngestQueue(), []
    monkeypatch.setattr("src.ingestion.queue.ingest_queue", library.queue)
    monkeypatch.setattr(routes_ingest, "get_metadata_store", lambda: library.store)
    monkeypatch.setattr(routes_ingest, "get_vector_store", lambda: library.vectors)
    monkeypatch.setattr(routes_ingest, "get_schema_registry", lambda: library.registry)

    async def nothing(*args, **kwargs):
        pass

    async def read(**kwargs):
        from types import SimpleNamespace
        library.read.append(kwargs)
        return SimpleNamespace(doc_id="new", filename="notes.txt", doc_type="txt", chunk_count=1)
    monkeypatch.setattr(library.queue, "start_worker", nothing)
    monkeypatch.setattr(routes_ingest, "ingest_document", read)
    for name in ("reconcile_lightrag_with_metadata", "hard_purge_lightrag"):
        monkeypatch.setattr(f"src.knowledge.graph_rag.{name}", nothing)
    await library.save(managing=["wan-owners"])
    app = create_app()

    async def ask(method, path, groups, **kwargs):
        headers = {"X-API-Key": "test-key-1", "Authorization": f"Bearer {create_token('ana', list(groups))}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            return await client.request(method, f"/api/v1{path}", headers=headers, **kwargs)
    library.ask = ask

    async def upload(groups, route="/ingest/async", **data):
        return await ask("POST", route, groups, files=FILE, data=data)
    library.upload = upload
    yield library


@pytest.mark.parametrize("route", ["/ingest", "/ingest/async"])
async def test_who_may_upload(service, route):
    async def status(groups, **data):
        response = await service.upload(groups, route, **data)
        return response.status_code, response.json().get("detail")
    wan = service.dataset.id
    assert (await status(MANAGER, dataset_id=wan))[0] == 200
    assert (await status(READER, dataset_id=wan))[0] == 403
    assert (await status(MANAGER))[0] == 422
    # A dataset that they can't read, that is off and that never existed look alike.
    hidden = await status(NO_READER, dataset_id=wan)
    assert hidden[0] == 404 and hidden == await status(MANAGER, dataset_id=service.other.id) == await status(MANAGER, dataset_id=999)
    await service.save(active=False)
    assert await status(MANAGER, dataset_id=wan) == hidden
    assert len(service.queue.list_jobs()) + len(service.read) == 1


async def test_an_upload_gets_the_groups_of_its_dataset(service):
    wan = service.dataset.id
    assert (await service.upload(MANAGER, dataset_id=wan, acl_groups='["ops"]')).status_code == 200
    for groups in ('["ops", "sales"]', '["wan-owners"]', "sales", '["ALL"]'):
        assert (await service.upload(MANAGER, dataset_id=wan, acl_groups=groups)).status_code == 403, groups
    assert [(j.acl_groups, j.inherited_groups) for j in service.queue.list_jobs()] == [(["ops"], ["ops"])]


async def test_all_groups_can_still_upload_anything(service):
    for data in ({}, {"acl_groups": '["sales"]'}, {"dataset_id": service.dataset.id, "acl_groups": '["sales"]'}):
        assert (await service.upload(["ALL"], **data)).status_code == 200
    assert {tuple(j.acl_groups) for j in service.queue.list_jobs()} == {("ALL",), ("sales",)}


@pytest.mark.parametrize("doc_id, groups, status", [
    ("a-1", MANAGER, 200), ("a-1", ["ALL"], 200), ("a-1", READER, 403), ("a-1", NO_READER, 403), ("a-1", ["sales"], 403),
    ("b-1", MANAGER, 403),                        # it has groups of its own, and they are in none of them
    ("b-1", [*MANAGER, "legal"], 200),
    ("elsewhere", MANAGER, 403),                  # they read it, but manage another dataset
    ("loose", MANAGER, 403), ("loose", ["ALL"], 200),
    ("missing", MANAGER, 404),
])
async def test_who_may_delete(service, doc_id, groups, status):
    await service.add("loose", ["ops"], dataset=0)
    response = await service.ask("DELETE", f"/documents/{doc_id}", groups)
    assert response.status_code == status
    kept = await service.store.get_document(doc_id) is not None
    assert kept == (status == 403) and (doc_id in service.finds("ALL")) == kept
    if status != 200:
        assert doc_id not in response.text


async def test_a_dataset_is_listed_only_to_those_who_can_read_it(service):
    async def listed(groups):
        return [(d["name"], d["can_manage"]) for d in (await service.ask("GET", "/datasets", groups)).json()]
    assert await listed(MANAGER) == [("WAN", True)]
    assert await listed(["ops", "lab"]) == [("WAN", False), ("Lab", False)]
    assert await listed(NO_READER) == await listed([]) == []
    assert await listed(["ALL"]) == [("WAN", True), ("Lab", True)]


async def test_an_open_dataset_is_read_by_everyone_and_changed_only_by_its_managers(service):
    async def files(*groups):
        return {d["doc_id"] for d in (await service.ask("GET", "/documents", groups)).json()}
    wan = service.dataset.id
    assert await files("lab") == set() and (await service.upload(NO_READER, dataset_id=wan)).status_code == 404
    await service.save(open_to_all=True)
    assert await files("lab") == {"a-1", "a-2"} and await files("ops") == {"a-1", "a-2", "elsewhere"} and await files() == {"a-1", "a-2"}
    assert [d["name"] for d in (await service.ask("GET", "/datasets", ["lab"])).json()] == ["WAN", "Lab"]
    assert (await service.upload(["lab"], dataset_id=wan)).status_code == 403
    assert (await service.ask("DELETE", "/documents/a-1", ["lab"])).status_code == 403
    assert (await service.upload(NO_READER, dataset_id=wan)).status_code == 200, "They read it like everyone, so they need no other group"
    await service.save(open_to_all=False)
    assert await files("lab", "@everyone") == set()
