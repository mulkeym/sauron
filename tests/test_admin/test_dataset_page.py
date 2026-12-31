"""The page where a dataset is managed."""
import re

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from src.admin import routes
from src.ingestion.queue import IngestQueue
from tests.panel import TOKEN
from tests.test_admin.test_dataset_access import library  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def page(library, monkeypatch):  # noqa: F811
    monkeypatch.setattr(routes, "get_metadata_store", lambda: library.store)
    monkeypatch.setattr(routes, "get_vector_store", lambda: library.vectors)
    monkeypatch.setattr(routes, "get_schema_registry", lambda: library.registry)
    await library.store.add_acl_group("engineering")
    app = FastAPI()
    app.include_router(routes.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sauron.test") as client:
        client.cookies.set("sauron_session", TOKEN)
        library.client, library.url = client, f"/admin/datasets/{library.dataset.id}"
        library.api = f"/admin/api/datasets/{library.dataset.id}"
        yield library


def words(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


FORM = {"name": "WAN", "description": "", "active": "on"}


async def test_everything_needs_an_administrator(page):
    page.client.cookies.clear()
    assert (await page.client.get(page.url)).status_code == 302
    for method, path in (("POST", page.api), ("POST", page.api + "/preview"), ("GET", "/admin/api/documents/a-1/access"),
                         ("POST", "/admin/api/documents/a-1/access"), ("POST", "/admin/api/documents/a-1/move")):
        assert (await page.client.request(method, path)).status_code == 401, path
    assert await page.groups_of("a-1") == ["ops"]


async def test_the_list_links_to_each_dataset_and_says_which_are_off(page):
    await page.save(active=False)
    html = (await page.client.get("/admin/datasets")).text
    assert f'href="{page.url}"' in html
    assert re.search(r"WAN.*?Off.*?Lab.*?On", words(html))


async def test_the_page_shows_documents_groups_and_tables(page):
    text = words((await page.client.get(page.url)).text)
    assert re.search(r"a-1\.pdf.*?Same as dataset.*?2 tables", text)
    assert re.search(r"b-1\.pdf.*?Own groups.*?legal", text)
    assert "elsewhere.pdf" not in text
    assert (await page.client.get("/admin/datasets/999")).status_code == 404


async def test_the_preview_says_what_saving_would_do(page):
    async def preview(**form):
        return words((await page.client.post(page.api + "/preview", data={**FORM, **form})).text)
    text = await preview(groups=["engineering"])
    assert "engineering gains access to 2 documents and 2 tables." in text
    assert "ops loses access to 2 documents and 2 tables." in text
    assert "1 document keeps its own groups" in text
    assert "Nobody will be able to use" in await preview(groups=[])
    assert "changes nobody's access" in await preview(groups=["ops"])
    off = await preview(groups=["ops"], active="")
    assert "leaves its 3 documents and 3 tables out of every answer" in off
    assert "isn't in Sauron's list of groups" in await preview(groups=["ops"])
    assert "isn't in Sauron's list" not in await preview(groups=["engineering"])
    assert await page.groups_of("a-1") == ["ops"]


async def test_saving_goes_back_to_the_page_with_a_note(page):
    reply = await page.client.post(page.api, data={**FORM, "name": "WAN docs", "groups": ["engineering"]})
    assert reply.status_code == 200
    assert reply.headers["HX-Redirect"] == page.url + "?done=saved"
    assert await page.groups_of("a-1") == ["engineering"]
    html = (await page.client.get(page.url + "?done=saved")).text
    assert "Saved" in words(html) and "WAN docs" in html
    assert "<script>alert" not in (await page.client.get(page.url + "?done=<script>alert(1)</script>")).text


@pytest.mark.parametrize("form, message", [
    ({"name": "Lab"}, "already called"), ({"name": " "}, "Give the dataset a name"),
    ({"groups": ["a,b"]}, "comma"), ({"groups": ["ALL"]}, "ALL")])
async def test_mistakes_are_explained_and_change_nothing(page, form, message):
    reply = await page.client.post(page.api, data={**FORM, "groups": ["engineering"], **form})
    assert reply.status_code == 422 and message in reply.json()["detail"]
    assert await page.groups_of("a-1") == ["ops"]


async def test_a_save_that_fails_says_so(page, monkeypatch):
    def broken(ids, groups):
        raise OSError("/secret/path is full")
    monkeypatch.setattr(page.vectors, "synchronize_document_acl", broken)
    reply = await page.client.post(page.api, data={**FORM, "groups": ["engineering"]})
    assert reply.status_code == 503 and "Save again" in reply.json()["detail"] and "secret" not in reply.text


async def test_unusual_names_are_shown_as_text(page):
    await page.save(["<b>x</b>"], name='"><script>alert(1)</script>')
    await page.store.update_document("a-1", filename="<img src=x>.pdf")
    for url in (page.url, "/admin/datasets", "/admin/documents", "/admin/api/documents/a-1/access",
                "/admin/api/documents/a-1/move", "/admin/api/documents/a-1/edit", "/admin/api/documents/a-1/row"):
        html = (await page.client.get(url)).text
        assert "<script>alert" not in html and "<img src=x>" not in html and "<b>x</b>" not in html, url


async def test_a_new_dataset_opens_its_page(page):
    reply = await page.client.post("/admin/api/datasets/create", data={"name": "New Site"})
    dataset = await page.store.get_dataset_by_slug("new-site")
    assert reply.headers["HX-Redirect"] == f"/admin/datasets/{dataset.id}?done=created"
    for name, message in (("New Site", "already called"), ("new site", "already"), ("", "name")):
        reply = await page.client.post("/admin/api/datasets/create", data={"name": name})
        assert reply.status_code == 422 and message in reply.json()["detail"]


async def test_one_documents_groups_can_be_changed(page):
    html = (await page.client.get("/admin/api/documents/a-1/access")).text
    assert "Same as the dataset" in words(html)
    url = "/admin/api/documents/a-1/access"
    reply = await page.client.post(url, data={"mode": "own", "groups": ["legal"]})
    assert reply.headers["HX-Redirect"] == page.url + "?done=access"
    assert await page.groups_of("a-1") == ["legal"]
    await page.client.post(url, data={"mode": "dataset"})
    assert await page.groups_of("a-1") == ["ops"]
    assert (await page.client.post(url, data={"mode": "own"})).status_code == 422, "Nobody at all is not a choice here"
    assert (await page.client.post("/admin/api/documents/zz/access", data={"mode": "dataset"})).status_code == 404


async def test_moving_shows_the_effect_first(page):
    url = "/admin/api/documents/a-1/move"
    html = (await page.client.get(url)).text
    assert "Lab" in html and "No dataset" in html
    effect = words((await page.client.post(url + "/preview", data={"dataset_id": page.other.id})).text)
    assert "lab gains access to 1 document and 2 tables." in effect and "ops loses access" in effect
    assert "changes nobody's access" in words(
        (await page.client.post(url + "/preview", data={"dataset_id": page.other.id, "keep": "on"})).text)
    reply = await page.client.post(url, data={"dataset_id": page.other.id})
    assert reply.headers["HX-Redirect"] == page.url + "?done=moved"
    assert await page.groups_of("a-1") == ["lab"]


async def test_a_restricted_document_keeps_its_groups_unless_told_otherwise(page):
    from bs4 import BeautifulSoup
    for doc_id, keeps in (("a-1", False), ("b-1", True)):
        html = BeautifulSoup((await page.client.get(f"/admin/api/documents/{doc_id}/move")).text, "html.parser")
        assert html.find("input", {"name": "keep"}).has_attr("checked") is keeps


async def test_moving_into_a_dataset_that_is_off_says_so(page):
    await page.save(active=False)
    effect = (await page.client.post("/admin/api/documents/elsewhere/move/preview", data={"dataset_id": page.dataset.id})).text
    assert "is off" in words(effect)
    # And the other way round: nobody's groups change, but answers can use it again.
    effect = words((await page.client.post("/admin/api/documents/a-1/move/preview", data={"dataset_id": 0})).text)
    assert "answers can use it again" in effect and "changes nobody's access" not in effect


async def test_the_documents_page_keeps_tables_and_ownership_right(page):
    reply = await page.client.put("/admin/api/documents/a-1", data={"category": "guides", "acl_groups": "legal"})
    assert reply.status_code == 200
    assert await page.groups_of("a-1") == ["legal"]
    doc = await page.store.get_document("a-1")
    assert doc.own_groups and doc.category == "guides"
    # Changing only the category keeps the document following its dataset.
    await page.client.put("/admin/api/documents/a-2", data={"category": "guides", "acl_groups": "ops"})
    assert not (await page.store.get_document("a-2")).own_groups
    head = re.search(r"<thead>.*?</thead>", (await page.client.get("/admin/documents")).text, re.S)[0]
    columns = len(re.findall(r"<th[ >]", head))
    for path in ("edit", "row"):
        html = (await page.client.get(f"/admin/api/documents/a-1/{path}")).text
        assert html.count("<td") == columns, "Rows must line up with the table"
    await page.save(active=False)
    assert re.search(r"a-1\.pdf WAN \(off\)", words((await page.client.get("/admin/documents")).text))


async def test_uploads_without_groups_follow_the_dataset(page, monkeypatch):
    from unittest.mock import AsyncMock
    queue = IngestQueue()
    monkeypatch.setattr(queue, "start_worker", AsyncMock())
    monkeypatch.setattr(routes, "ingest_queue", queue)
    empty = await page.store.add_dataset("New", "new")
    for groups, dataset in (("", page.dataset), ("ops", page.dataset), ("legal", page.dataset), ("", empty)):
        await page.client.post("/admin/api/documents/upload", files={"files": ("x.txt", b"hello")},
                               data={"dataset_id": dataset.id, "acl_groups": groups})
    jobs = sorted(queue.list_jobs(), key=lambda j: j.created_at)
    assert [(j.acl_groups, j.inherited_groups) for j in jobs] == [
        (["ops"], ["ops"]), (["ops"], ["ops"]), (["legal"], None), ([], [])]


async def test_a_loaded_document_gets_the_groups_its_dataset_has_by_then(page, monkeypatch, tmp_path):
    """The groups are changed while the document is still being read."""
    from unittest.mock import AsyncMock
    from src.config import settings
    from src.ingestion.prepared import prepare_document
    monkeypatch.setattr(settings, "source_originals_dir", str(tmp_path / "originals"))
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", prepare_document)
    monkeypatch.setattr("src.ingestion.embedder.embed_texts", lambda texts, *a, **k: [[0.1] * 3 for _ in texts])
    monkeypatch.setattr("src.knowledge.graph_rag.insert_document", AsyncMock())
    monkeypatch.setattr("src.api.routes_ingest.get_schema_registry", lambda: page.registry)
    changed = []

    def summary(**kwargs):
        if not changed:
            import asyncio
            changed.append(asyncio.run_coroutine_threadsafe(page.save(["engineering"]), loop).result(20))
        return "A summary"
    import asyncio
    loop = asyncio.get_running_loop()
    monkeypatch.setattr("src.generation.llm_client.generate", summary)
    queue, upload = IngestQueue(), tmp_path / "late.txt"
    upload.write_text("Uplinks are redundant. " * 30)
    job = queue.get_job(queue.enqueue("late.txt", str(upload), ["ops"], "t", category="uncategorized",
                                      dataset_id=page.dataset.id, auto_categorize=False, build_graph=False,
                                      inherited_groups=["ops"]))
    await queue._process_job(job, page.vectors, page.store)
    assert changed and not job.error
    assert await page.groups_of(job.doc_id) == ["engineering"]
    assert not (await page.store.get_document(job.doc_id)).own_groups


async def test_saving_a_form_that_is_out_of_date_is_refused(page):
    from bs4 import BeautifulSoup

    async def seen(url):
        return BeautifulSoup((await page.client.get(url)).text, "html.parser").find("input", {"name": "seen"})["value"]
    row, access = "/admin/api/documents/a-1/edit", "/admin/api/documents/a-1/access"
    old = {"dataset": await seen(page.url), "row": await seen(row), "access": await seen(access)}
    await page.save(["engineering"])
    for reply in (await page.client.post(page.api, data={**FORM, "groups": ["ops"], "seen": old["dataset"]}),
                  await page.client.put("/admin/api/documents/a-1", data={"category": "x", "acl_groups": "ops", "seen": old["row"]}),
                  await page.client.post(access, data={"mode": "own", "groups": ["ops"], "seen": old["access"]})):
        assert reply.status_code == 409 and "Reload" in reply.json()["detail"]
    assert await page.groups_of("a-1") == ["engineering"]
    reply = await page.client.put("/admin/api/documents/a-1", data={"category": "x", "acl_groups": "engineering", "seen": await seen(row)})
    assert reply.status_code == 200


async def test_editing_a_connector_keeps_it_in_a_dataset_that_is_off(page):
    from bs4 import BeautifulSoup
    await page.store.add_web_connector(name="w", base_url="https://w.example", dataset_id=page.dataset.id, acl_groups=[])
    await page.save(active=False)
    html = BeautifulSoup((await page.client.get("/admin/connectors")).text, "html.parser")
    chosen = [o.text for select in html.find_all("select", {"name": "dataset_id"}) for o in select.find_all("option", selected=True)]
    assert chosen == ["WAN (off)"]


async def test_documents_wait_for_a_dataset_without_groups(page):
    empty = await page.store.add_dataset("New", "new")
    await page.add("n-1", ["finance"], dataset=empty.id, own_groups=False)
    text = words((await page.client.get(f"/admin/datasets/{empty.id}")).text)
    assert "finance, until you choose who can use the dataset" in text
    assert "Choose who can use this dataset" in text and "loses access" not in text


async def test_connectors_without_groups_store_none(page):
    form = {"name": "wiki", "base_url": "https://wiki.example", "dataset_id": page.dataset.id}
    await page.client.post("/admin/api/connectors/create", data=form)
    connector = (await page.store.list_web_connectors())[0]
    assert connector.acl_groups == []
    await page.client.post(f"/admin/api/connectors/{connector.id}/update", data={**form, "acl_groups": "legal"})
    assert (await page.store.get_web_connector(connector.id)).acl_groups == ["legal"]
    await page.client.post(f"/admin/api/connectors/{connector.id}/update", data=form)
    assert (await page.store.get_web_connector(connector.id)).acl_groups == []


async def test_crawled_pages_take_the_datasets_groups(page):
    from src.ingestion.web_crawler import connector_groups
    connector = await page.store.add_web_connector(name="w", base_url="https://w.example", dataset_id=page.dataset.id, acl_groups=[])
    assert await connector_groups(connector, page.store) == (["ops"], ["ops"])
    await page.store.update_web_connector(connector.id, acl_groups=["legal"])
    assert await connector_groups(connector, page.store) == (["legal"], None)
    # Connectors used to get a copy of the dataset's groups. That isn't a choice of their own,
    # also when the dataset changes just before the crawl looks.
    await page.store.update_web_connector(connector.id, acl_groups=["ops"])
    copied = await page.store.get_web_connector(connector.id)
    assert await connector_groups(copied, page.store) == (["ops"], ["ops"])
    await page.save(["engineering"])
    assert await connector_groups(copied, page.store) == (["engineering"], ["engineering"])


async def test_api_uploads_follow_the_dataset_too(page, monkeypatch):
    from src.api import routes_ingest
    from types import SimpleNamespace
    monkeypatch.setattr(routes_ingest, "get_metadata_store", lambda: page.store)
    user = SimpleNamespace(groups=["mine", "ALL"])  # others: tests/test_api/test_managing.py
    resolve = routes_ingest._resolve_ingest_groups
    assert await resolve("[]", page.dataset.id, user) == (["ops"], ["ops"])
    assert await resolve('["legal"]', page.dataset.id, user) == (["legal"], None)
    assert await resolve('["ops"]', page.dataset.id, user) == (["ops"], ["ops"])
    assert await resolve("[]", 0, user) == (["mine", "ALL"], None)
    empty = await page.store.add_dataset("New", "new")
    assert await resolve("[]", empty.id, user) == (["mine", "ALL"], [])


async def test_what_is_inside_a_form_does_not_take_over_its_htmx_settings(page):
    """htmx hands a form's settings down. The preview must not get the form's "show nothing"."""
    from bs4 import BeautifulSoup
    for url in (page.url, "/admin/api/documents/a-1/move"):
        form = next(f for f in BeautifulSoup((await page.client.get(url)).text, "html.parser").find_all("form", {"hx-swap": "none"})
                    if f.find(attrs={"hx-post": True}))
        assert form.get("hx-disinherit") == "*", url
