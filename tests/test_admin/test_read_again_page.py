"""The "Read again" buttons on the pages with documents."""
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup

from src.admin import routes
from src.config import settings
from src.ingestion.queue import IngestQueue
from tests.test_admin.test_dataset_access import library  # noqa: F401
from tests.test_admin.test_dataset_page import page, words  # noqa: F401

pytestmark = pytest.mark.asyncio
URL = "/admin/api/documents/read-again"


@pytest.fixture
def queue(page, monkeypatch, tmp_path):  # noqa: F811
    """The original of a-1 was kept, and those of the other documents were not."""
    queue = IngestQueue()
    monkeypatch.setattr(queue, "start_worker", AsyncMock())
    monkeypatch.setattr(routes, "ingest_queue", queue)
    monkeypatch.setattr(settings, "source_originals_dir", str(tmp_path / "originals"))
    return queue


async def keep(page, doc_id):  # noqa: F811
    import hashlib
    from pathlib import Path
    raw = doc_id.encode()
    digest = hashlib.sha256(raw).hexdigest()
    folder = Path(settings.source_originals_dir) / doc_id
    folder.mkdir(parents=True)
    (folder / f"{digest}.blob").write_bytes(raw)
    await page.store.update_document(doc_id, content_hash=digest)


async def test_it_needs_an_administrator(page, queue):  # noqa: F811
    await keep(page, "a-1")
    page.client.cookies.clear()
    assert (await page.client.post(URL, data={"doc_ids": ["a-1"]})).status_code == 401
    assert not queue.list_jobs()


async def test_a_document_is_queued(page, queue):  # noqa: F811
    await keep(page, "a-1")
    reply = await page.client.post(URL, data={"doc_ids": ["a-1"]})
    [job] = queue.list_jobs()
    assert (job.doc_id, job.filename, job.dataset_id) == ("a-1", "a-1.pdf", page.dataset.id)
    assert "a-1.pdf is being read again" in words(reply.text) and "/admin/queue" in reply.text
    queue.start_worker.assert_awaited_once()


async def test_documents_without_an_original_are_named(page, queue):  # noqa: F811
    await keep(page, "a-1")
    await page.store.update_document("b-1", filename="<b>1.pdf")
    reply = await page.client.post(URL, data={"doc_ids": ["a-1", "b-1", "gone"]})
    assert [job.doc_id for job in queue.list_jobs()] == ["a-1"]
    assert "a-1.pdf is being read again" in words(reply.text)
    assert "&lt;b&gt;1.pdf" in reply.text and "<b>1" not in reply.text
    assert "upload" in words(reply.text)


async def test_several_documents_are_counted(page, queue):  # noqa: F811
    for doc_id in ("a-1", "a-2"):
        await keep(page, doc_id)
    reply = await page.client.post(URL, data={"doc_ids": ["a-1", "a-2"]})
    assert "2 documents are being read again" in words(reply.text) and len(queue.list_jobs()) == 2


async def test_the_pages_offer_it_where_it_can_work(page, queue):  # noqa: F811
    await keep(page, "a-1")
    for url in ("/admin/documents", page.url):
        html = BeautifulSoup((await page.client.get(url)).text, "html.parser")
        buttons = {b["data-doc"]: b for b in html.find_all("button", {"data-doc": True})}
        assert {"a-1", "a-2", "b-1"} <= set(buttons), url
        assert all(b.text.strip() == "Read again" and b["hx-post"] == URL for b in buttons.values())
        assert not buttons["a-1"].has_attr("disabled")
        assert buttons["a-2"].has_attr("disabled") and "original" in buttons["a-2"].parent["title"]
        assert html.find(id="read-again-status"), url


async def test_a_row_keeps_its_button_after_it_was_edited(page, queue):  # noqa: F811
    await keep(page, "a-1")
    reply = await page.client.put("/admin/api/documents/a-1", data={"category": "guides", "acl_groups": "ops"})
    for html in (reply.text, (await page.client.get("/admin/api/documents/a-1/row")).text):
        assert not BeautifulSoup(html, "html.parser").find("button", {"data-doc": "a-1"}).has_attr("disabled")


async def test_the_queue_shows_names_and_errors_as_text(page, queue):  # noqa: F811
    await keep(page, "a-1")
    await page.store.update_document("a-1", filename="<b>1.pdf")
    await page.client.post(URL, data={"doc_ids": ["a-1"]})
    [job] = queue.list_jobs()
    waiting = (await page.client.get("/admin/api/queue/status")).text
    assert "Waiting to be read again" in waiting
    queue.fail_job(job.job_id, "Line <3> is broken")
    failed = (await page.client.get("/admin/api/queue/status")).text
    for html in (waiting, failed):
        assert "&lt;b&gt;1.pdf" in html and "<b>1" not in html
    assert "Line &lt;3&gt; is broken" in failed
