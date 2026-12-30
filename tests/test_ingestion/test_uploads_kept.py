"""An upload is in the database until its file is ready, so a restart or a failure is told and not forgotten."""
import asyncio

import pytest

from src.datasets.removal import delete_document
from src.ingestion.queue import ALREADY, Busy, IngestQueue, IngestStep
from src.sources.storage import OriginalStore
from tests.pdf_maker import make_pdf
from tests.test_ingestion.test_read_again import GUIDE, shelf  # noqa: F401

pytestmark = pytest.mark.asyncio
OTHER = [["Every branch router now keeps three uplinks to the hub site.", "The third one is a mobile connection."]]


@pytest.fixture
def desk(shelf, monkeypatch):  # noqa: F811
    """Uploading the way the page and the programming interface do it."""
    async def nothing(*args, **kwargs):
        pass
    monkeypatch.setattr("src.knowledge.graph_rag.reconcile_lightrag_with_metadata", nothing)

    async def submit(pages=GUIDE, name="guide.pdf", content=None, **fields):
        path = shelf.folder / f"upload-{len(list(shelf.folder.glob('upload-*')))}{name[name.rfind('.'):]}"
        path.write_bytes(content if content is not None else make_pdf(pages))
        fields = {"uploaded_by": "ana", "file_path": str(path), "filename": name, "size": path.stat().st_size, **fields}
        if fields.get("action", "add") == "add":
            fields = {"acl_groups": ["ops"], "inherited_groups": ["ops"], "dataset_id": shelf.dataset.id, "category": "guides",
                      "auto_categorize": False, "build_graph": False, **fields}
        return shelf.queue.get_job(await shelf.queue.submit(shelf.store, **fields))
    shelf.submit = submit

    async def work():
        shelf.queue._queue = asyncio.Queue()
        for job in reversed(shelf.queue.list_jobs()):
            if job.step == IngestStep.QUEUED:
                shelf.queue._queue.put_nowait(job.job_id)
        worker = asyncio.create_task(shelf.queue._worker_loop(shelf.vectors, shelf.store))
        await asyncio.wait_for(shelf.queue._queue.join(), 60)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        shelf.queue._queue = None
    shelf.work = work

    async def kept():
        return [(u.filename, u.action, u.state) for u in await shelf.store.list_uploads()]
    shelf.kept = kept

    async def log(doc_id=None):
        return [(a.who, a.action, a.filename) for a in reversed(await shelf.store.list_activity(doc_id))]
    shelf.log = log
    return shelf


async def test_an_upload_is_kept_until_its_file_is_ready(desk):
    job = await desk.submit()
    assert await desk.kept() == [("guide.pdf", "add", "open")]
    [upload] = await desk.store.list_uploads()
    assert (upload.uploaded_by, upload.dataset_id, upload.size) == ("ana", desk.dataset.id, job.size) and job.size > 500
    assert upload.acl_groups == ["ops"] and upload.follows
    await desk.work()
    assert job.step == IngestStep.COMPLETE and await desk.kept() == []


async def test_after_a_restart_an_open_upload_is_called_interrupted(desk):
    doc = await desk.load()
    await desk.submit(OTHER)
    await desk.submit(OTHER, action="replace", doc=doc)
    await desk.store.interrupt_uploads()
    uploads = {u.action: u for u in await desk.store.list_uploads()}
    assert {u.state for u in uploads.values()} == {"interrupted"}
    assert uploads["add"].fix == "Upload it again." and "restarted" in uploads["add"].why
    assert "earlier one stays in use" in uploads["replace"].why


async def test_stopping_sauron_leaves_open_uploads_for_the_next_start(desk, monkeypatch):
    started = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await asyncio.sleep(60)
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", slow)
    await desk.submit()
    await desk.queue.start_worker(desk.vectors, desk.store)
    await asyncio.wait_for(started.wait(), 20)
    await desk.queue.stop_worker()
    assert await desk.kept() == [("guide.pdf", "add", "open")]


async def test_a_failed_upload_keeps_its_reason_until_the_file_is_uploaded_again(desk):
    await desk.submit(name="Old plan.vsd", content=b"old")
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert failed.state == "failed" and "older Visio" in failed.why and ".vsdx" in failed.fix
    await desk.submit(name="Old plan.vsd", content=b"old")
    assert await desk.kept() == [("Old plan.vsd", "add", "open")]
    await desk.submit(name="Other.vsd", content=b"old")
    assert len(await desk.kept()) == 2


async def test_no_program_text_reaches_the_reason(desk, monkeypatch):
    async def broken(*args, **kwargs):
        raise KeyError("/app/src/something.py")
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", broken)
    job = await desk.submit()
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert "/app" not in failed.why + failed.fix and "Traceback" in job.error


async def test_stopping_while_the_graph_is_built_keeps_the_file(desk, monkeypatch):
    started = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await asyncio.sleep(60)
    monkeypatch.setattr("src.knowledge.graph_rag.insert_document", slow)
    job = await desk.submit(build_graph=True)
    await desk.queue.start_worker(desk.vectors, desk.store)
    await asyncio.wait_for(started.wait(), 40)
    assert job.stored and await desk.kept() == []  # answers use it by now, so it is ready
    rows = desk.rows()
    await desk.queue.stop_worker()
    assert await desk.store.get_document(job.doc_id) and desk.rows() == rows and rows


async def test_an_upload_that_waits_can_be_cancelled(desk):
    first, second = await desk.submit(), await desk.submit(OTHER, name="other.pdf")
    assert await desk.queue.cancel(desk.store, first.job_id)
    assert await desk.kept() == [("other.pdf", "add", "open")] and not (desk.folder / "upload-0.pdf").exists()
    await desk.work()
    assert [d.filename for d in await desk.store.list_documents()] == ["other.pdf"]
    assert not await desk.queue.cancel(desk.store, second.job_id)


async def test_replacing_keeps_the_document_and_takes_everything_from_the_new_file(desk):
    old = await desk.load()
    seen = []

    async def during():
        doc = await desk.store.get_document(old.doc_id)
        seen.append((doc.filename, "three uplinks" in str([r for r in desk.rows() if r[0] == old.doc_id])))
    desk.during, desk.summary = during, {"summary": ""}
    job = await desk.submit(OTHER, name="guide v2.pdf", action="replace", doc=old)
    await desk.work()
    [new] = await desk.store.list_documents()
    assert not job.error and seen == [("guide.pdf", False)]  # the earlier one answered until the end
    assert (new.doc_id, new.dataset_id, new.acl_groups, new.category) == (old.doc_id, old.dataset_id, ["ops"], "guides")
    assert (new.filename, new.uploaded_by) == ("guide v2.pdf", "ana") and new.created_at > old.created_at
    assert new.content_hash != old.content_hash and new.reading["pages"] == 1 and new.source_url == ""
    assert new.summary == ""  # what was written about the old file doesn't describe this one
    text = str(desk.rows())
    assert "three uplinks" in text and "twouplinks" not in text.replace(" ", "") and desk.tables() == {}
    originals = OriginalStore()
    assert originals.kept(new.doc_id, new.content_hash) and not originals.kept(new.doc_id, old.content_hash)
    assert await desk.kept() == []


async def test_if_the_new_version_fails_the_earlier_one_stays_as_it_was(desk, monkeypatch):
    old = await desk.load()
    before = await desk.everything()

    def broken(*args, **kwargs):
        raise RuntimeError("The disk is full")
    monkeypatch.setattr(desk.vectors, "replace_document", broken)
    await desk.submit(OTHER, action="replace", doc=old)
    await desk.work()
    assert await desk.everything() == before
    [failed] = await desk.store.list_uploads()
    assert (failed.state, failed.doc_id) == ("failed", old.doc_id) and "earlier one stays in use" in failed.why
    assert OriginalStore().kept(old.doc_id, old.content_hash) and len(list((desk.folder / "originals" / old.doc_id).iterdir())) == 1


async def test_a_file_is_changed_by_one_person_at_a_time(desk):
    old = await desk.load()
    await desk.submit(OTHER, action="replace", doc=old)
    with pytest.raises(Busy):
        await desk.submit(GUIDE, action="replace", doc=old, uploaded_by="raj")
    with pytest.raises(Busy):
        await desk.queue.submit(desk.store, action="read again", doc=old, uploaded_by="raj")
    assert len(await desk.kept()) == 1


async def test_a_file_deleted_while_its_new_version_is_read_does_not_come_back(desk):
    old = await desk.load()

    async def during():
        await delete_document(desk.store, desk.vectors, desk.registry, old.doc_id, "raj")
    desk.during = during
    await desk.submit(OTHER, action="replace", doc=old)
    await desk.work()
    assert await desk.store.list_documents() == [] and desk.rows() == []
    [failed] = await desk.store.list_uploads()
    assert "deleted" in failed.why and failed.fix.startswith("Upload it again")


async def test_the_same_file_again_is_reported_only_to_those_who_can_see_it(desk):
    doc = await desk.load()
    same = make_pdf(GUIDE, spaces=False)
    hidden = await desk.submit(name="copy.pdf", content=same, reader_groups=["lab"], acl_groups=["lab"], inherited_groups=None, dataset_id=0)
    await desk.work()
    assert not hidden.error and len(await desk.store.list_documents()) == 2
    await delete_document(desk.store, desk.vectors, desk.registry, hidden.doc_id, "raj")
    seen = await desk.submit(name="copy.pdf", content=same, reader_groups=["ops"])
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert failed.why == "This file is already here, as guide.pdf." and "Read again" in failed.fix
    assert doc.doc_id not in failed.why + failed.fix and "Duplicate" in seen.error


async def test_a_copy_for_people_who_cannot_read_the_first_one_is_no_duplicate(desk):
    await desk.load()  # read by "ops"
    same = make_pdf(GUIDE, spaces=False)
    lab = await desk.store.add_dataset("Lab", "lab", default_acl_groups=["ops", "lab"])
    here = {"content": same, "reader_groups": ["ops", "lab"], "dataset_id": lab.id}
    copy = await desk.submit(name="copy.pdf", acl_groups=["ops", "lab"], inherited_groups=["ops", "lab"], **here)
    await desk.work()
    assert not copy.error and len(await desk.store.list_documents()) == 2
    narrow = await desk.store.add_dataset("Night shift", "night", default_acl_groups=["ops"])
    await desk.submit(name="third.pdf", **here | {"dataset_id": narrow.id})
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert failed.why.startswith(ALREADY + "in the dataset ") and "Everyone who can read this dataset" in failed.fix


async def test_a_copy_of_a_file_outside_every_dataset_says_where_that_is(desk):
    same = make_pdf(GUIDE)
    first = await desk.submit(content=same, dataset_id=0, inherited_groups=None)
    await desk.work()
    assert (await desk.store.get_document(first.doc_id)).dataset_id == 0
    await desk.submit(name="copy.pdf", content=same, reader_groups=["ops"])
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert failed.why == "This file is already in Sauron, as guide.pdf, but in no dataset." and "administrator" in failed.fix


async def test_replacing_a_file_with_itself_says_so(desk):
    old = await desk.load()
    await desk.submit(content=make_pdf(GUIDE, spaces=False), action="replace", doc=old)
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert "the same file" in failed.why and "Read again" in failed.fix


async def test_every_change_is_recorded_with_who_made_it(desk):
    job = await desk.submit()
    await desk.work()
    doc = await desk.store.get_document(job.doc_id)
    await desk.submit(OTHER, name="guide v2.pdf", action="replace", doc=doc, uploaded_by="raj")
    await desk.work()
    doc = await desk.store.get_document(job.doc_id)
    await desk.queue.submit(desk.store, action="read again", doc=doc, uploaded_by="sam")
    await desk.work()
    assert await desk.kept() == []
    await delete_document(desk.store, desk.vectors, desk.registry, doc.doc_id, "ana")
    await delete_document(desk.store, desk.vectors, desk.registry, doc.doc_id, "ana")  # nothing left to delete
    assert await desk.log(doc.doc_id) == [("ana", "added", "guide.pdf"), ("raj", "replaced", "guide v2.pdf"),
                                          ("sam", "read again", "guide v2.pdf"), ("ana", "deleted", "guide v2.pdf")]
    assert {a.dataset_id for a in await desk.store.list_activity()} == {desk.dataset.id}
    assert await desk.log("another") == []


async def test_a_success_clears_earlier_failures_of_the_same_file(desk, monkeypatch):
    old = await desk.load()
    desk.embedding_fails = True
    await desk.queue.submit(desk.store, action="read again", doc=old, uploaded_by="ana")
    await desk.work()
    [failed] = await desk.store.list_uploads()
    assert failed.action == "read again" and "couldn't be read again" in failed.why
    desk.embedding_fails = False
    await desk.queue.submit(desk.store, action="read again", doc=old, uploaded_by="ana")
    await desk.work()
    assert await desk.kept() == []


async def test_a_new_queue_has_no_uploads(desk):
    assert IngestQueue().list_jobs() == []


CONFIG = b"hostname edge-1\ninterface wan0\n description first uplink to the hub site\n"


async def test_every_uploaded_file_can_be_downloaded_and_read_again(desk):
    """Configurations and notes too, not only office files."""
    job = await desk.submit(name="edge-1.cfg", content=CONFIG)
    await desk.work()
    doc = await desk.store.get_document(job.doc_id)
    assert OriginalStore().kept(doc.doc_id, doc.content_hash)
    again = desk.queue.get_job(await desk.queue.submit(desk.store, action="read again", doc=doc, uploaded_by="raj"))
    await desk.work()
    assert again.step == IngestStep.COMPLETE, again.error


async def test_a_new_version_of_a_text_file_is_kept_too(desk):
    job = await desk.submit(name="edge-1.cfg", content=CONFIG)
    await desk.work()
    doc = await desk.store.get_document(job.doc_id)
    await desk.submit(name="edge-1.cfg", content=CONFIG + b" mtu 1400\n", action="replace", doc=doc)
    await desk.work()
    now = await desk.store.get_document(job.doc_id)
    assert now.content_hash != doc.content_hash and OriginalStore().kept(now.doc_id, now.content_hash)


async def test_a_crawled_page_has_no_original(desk):
    """It is a text that Sauron wrote from a web page."""
    path = desk.folder / "page.md"
    path.write_text("# Status\nThe page as text, converted by the crawler.\n")
    job = desk.queue.get_job(desk.queue.enqueue("page.md", str(path), ["ops"], "crawler", source_url="https://example.com/status",
                                                auto_categorize=False, build_graph=False))
    await desk.work()
    doc = await desk.store.get_document(job.doc_id)
    assert not OriginalStore().kept(doc.doc_id, doc.content_hash)
