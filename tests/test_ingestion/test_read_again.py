"""Reading a stored document again replaces its content, and nothing else about it."""
import asyncio
import io
from types import SimpleNamespace

import duckdb
import pytest
import pytest_asyncio

from src.config import settings
from src.datasets import service
from src.db.metadata import MetadataStore
from src.db.schema_registry import SchemaRegistry
from src.ingestion.queue import IngestQueue, IngestStep
from src.retrieval.models import ChunkMetadata
from src.retrieval.vector_store import VectorStore
from src.sources.storage import OriginalStore
from tests.pdf_maker import make_pdf

pytestmark = pytest.mark.asyncio

PLAN = [["Site", "Uplink", "Management address"]] + [[f"Example-{n}", f"{n}00 Mbps", f"192.0.2.{n}"] for n in range(1, 6)]
GUIDE = [["Every branch router keeps two uplinks to the hub site.",
          "The second one takes over when the first has been silent for ten seconds.",
          "Neither may share a carrier.", "Both report their state to the controller once a minute.", PLAN],
         ["Replace a failed uplink before the next change window.",
          "Tell the operations team first, because they silence the alarms for that branch.",
          "Record the serial number.", "A branch without any uplink is an emergency at all hours of the day."]]


@pytest_asyncio.fixture
async def shelf(tmp_path, monkeypatch):
    """Real storage and PDF reading, with stand-ins for the models."""
    from src.figures import storage
    from src.ingestion import pdf_extract
    from src.ingestion.figure_extract import undescribed_note
    from src.ingestion.prepared import prepare_document
    for name, value in dict(lancedb_path=str(tmp_path / "lance"), lancedb_table_name="chunks", embedding_dimension=3,
                            tabular_duckdb_path=str(tmp_path / "tables.duckdb"), figure_extraction_enabled=False,
                            figure_store_enabled=True, source_originals_dir=str(tmp_path / "originals"),
                            technical_structure_enabled=True).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(service, "_lock", asyncio.Lock())
    monkeypatch.setattr(storage, "FIGURE_ROOT", tmp_path / "figures")
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path / 'records.db'}")
    await store.init()
    lib = SimpleNamespace(store=store, vectors=VectorStore(), registry=SchemaRegistry(), queue=IngestQueue(), folder=tmp_path,
                          summary={"summary": "Two uplinks for every branch."}, colors=[], graph=[], paths=[],
                          during=None, embedding_fails=False, describes=True, notes=[])
    lib.dataset = await store.add_dataset("WAN", "wan", default_acl_groups=["ops"])

    async def extract(path, filename="", progress_cb=None, **overrides):
        lib.paths.append(path)
        prepared = await prepare_document(path, filename)
        prepared.warnings = [*prepared.warnings, *lib.notes]
        if lib.colors:
            prepared.pdf.figure_records, prepared.figure_staging = lib.draw(tmp_path / f"drawn-{len(lib.paths)}")
            if note := undescribed_note(prepared.pdf.figure_records):
                prepared.warnings.append(note)
        return prepared

    def draw(folder):
        from PIL import Image
        from src.ingestion.figure_extract import FigureRecord
        records = []
        with storage.extraction_assets(folder):
            for number, color in enumerate(lib.colors, 1):
                image = io.BytesIO()
                Image.new("RGB", (40, 30), color).save(image, format="PNG")
                records.append(FigureRecord(f"p{number}-fig-001", f"A {color} drawing" if lib.describes else "No description", "diagram",
                                            page=number - 1, content_hash=color,
                                            analysis_status="complete" if lib.describes else "unavailable",
                                            assets=storage.save_region(SimpleNamespace(image_bytes=image.getvalue()))))
        return records, storage.FigureStore().handoff(folder)
    lib.draw = draw

    def embed(texts, *a, **k):
        if lib.embedding_fails:
            raise RuntimeError("The embedding model is not reachable")
        return [[0.1, 0.2, 0.3] for _ in texts]
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", extract)
    for place in ("embedder", "tabular_ingest"):
        monkeypatch.setattr(f"src.ingestion.{place}.embed_texts", embed)
    monkeypatch.setattr("src.generation.llm_client.generate", lambda **k: "")

    def summarize(*a, **k):
        if lib.during:
            asyncio.run_coroutine_threadsafe(lib.during(), lib.loop).result(20)
        return dict(lib.summary)
    lib.loop = asyncio.get_running_loop()
    monkeypatch.setattr("src.ingestion.metadata_extractor.extract_metadata", summarize)
    monkeypatch.setattr("src.api.routes_ingest.get_schema_registry", lambda: lib.registry)
    monkeypatch.setattr("src.api.routes_ingest.get_hint_store", lambda: None)

    async def insert(text, doc_id="", filename="", **options):
        lib.graph.append((doc_id, text, options))

    async def counts(doc_id=None):
        return (lib.in_graph, lib.in_graph)
    lib.in_graph = 0
    monkeypatch.setattr("src.knowledge.graph_rag.insert_document", insert)
    monkeypatch.setattr("src.knowledge.graph_rag.get_graph_counts", counts)
    monkeypatch.setattr("src.knowledge.graph_rag.get_document_graph_counts", counts)

    real_gap = pdf_extract._word_gap

    async def load(pages=GUIDE, name="guide.pdf"):
        """Load a PDF without space characters the way it was read before, as one long word a line."""
        path = tmp_path / name
        path.write_bytes(make_pdf(pages, spaces=False))
        monkeypatch.setattr(pdf_extract, "_word_gap", lambda page: {})
        job = lib.queue.get_job(lib.queue.enqueue(
            name, str(path), ["ops"], "sam", category="guides", dataset_id=lib.dataset.id, source_url="https://docs.example/guide",
            auto_categorize=False, build_graph=False, inherited_groups=["ops"]))
        await lib.queue._process_job(job, lib.vectors, store)
        monkeypatch.setattr(pdf_extract, "_word_gap", real_gap)
        assert not job.error, job.error
        return await store.get_document(job.doc_id)
    lib.load = load

    async def read_again(doc):
        """As the worker does it."""
        job = lib.queue.get_job(lib.queue.enqueue_read_again(doc))
        lib.queue._queue = asyncio.Queue()
        lib.queue._queue.put_nowait(job.job_id)
        worker = asyncio.create_task(lib.queue._worker_loop(lib.vectors, store))
        await asyncio.wait_for(lib.queue._queue.join(), 60)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        return job
    lib.read_again = read_again

    def rows(where="true"):
        found = lib.vectors.table.search().where(where).limit(None).to_list()
        return sorted(((r["doc_id"], r["chunk_size_tier"], r["chunk_index"], r["content_type"], r["text"],
                        tuple(r["acl_groups"]), r["category"]) for r in found))
    lib.rows = rows

    def tables():
        with duckdb.connect(settings.tabular_duckdb_path) as con:
            return {name: con.execute(f'SELECT * FROM "{name}"').fetchall()
                    for (name,) in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    lib.tables = tables

    async def everything():
        """All that is stored, to see that nothing changed."""
        doc_fields = [{c.name: getattr(d, c.name) for c in d.__table__.columns} for d in await store.list_documents()]
        figures = await store.list_figures([d["doc_id"] for d in doc_fields])
        files = sorted(str(p.relative_to(tmp_path)) for p in (tmp_path / "figures").rglob("*.png"))
        return rows(), tables(), doc_fields, figures, files, sorted(s.table for s in await store.load_all_schemas()), \
            sorted(s.table for s in lib.registry.list_all())
    lib.everything = everything
    yield lib
    await store.engine.dispose()


async def test_the_text_is_replaced_and_the_document_stays_the_same(shelf):
    before = await shelf.load()
    assert "twouplinks" in str(shelf.rows()).replace(" ", "") and "two uplinks" not in str(shelf.rows())
    job = await shelf.read_again(before)

    assert (job.step, job.error) == (IngestStep.COMPLETE, "")
    [after] = await shelf.store.list_documents()
    rows = shelf.rows()
    assert {r[0] for r in rows} == {before.doc_id} == {after.doc_id}
    assert "keeps two uplinks to the hub site" in str(rows) and "keepstwouplinks" not in str(rows)
    assert {r[1] for r in rows} == {"small", "medium", "large", "xlarge", "summary", "table_row"}
    for field in ("filename", "doc_type", "acl_groups", "own_groups", "dataset_id", "category", "content_hash",
                  "source_url", "uploaded_by", "created_at"):
        assert getattr(after, field) == getattr(before, field), field
    assert after.chunk_count == len([r for r in rows if r[1] == "medium"])


async def test_the_original_is_kept_and_the_working_copy_is_not(shelf):
    doc = await shelf.load()
    await shelf.read_again(doc)
    stream, _ = OriginalStore().open_verified(doc.doc_id, doc.content_hash)
    stream.close()
    assert len(shelf.paths) == 2 and not shelf.paths[1].exists()
    assert [p.name for p in (shelf.folder / "originals").iterdir()] == [doc.doc_id]


async def test_its_tables_are_replaced(shelf):
    from src.ingestion.tabular_store import duckdb_table_name
    doc = await shelf.load()
    await shelf.read_again(doc)
    [(name, rows)] = shelf.tables().items()
    assert name.startswith(duckdb_table_name(doc.doc_id, ""))
    assert ("Example-3", "300 Mbps", "192.0.2.3") in rows
    [stored], [live] = await shelf.store.load_all_schemas(), shelf.registry.list_all()
    assert stored.table == live.table == name and stored.acl_groups == live.acl_groups == ["ops"]
    assert [c.name for c in live.columns] == ["site", "uplink", "management_address"]
    assert doc.doc_id in live.description or "document" not in live.description


async def test_a_table_that_is_no_longer_found_is_removed(shelf, monkeypatch):
    doc = await shelf.load()
    assert shelf.tables()
    monkeypatch.setattr("src.ingestion.pdf_extract._extract_page_tables", lambda *a, **k: [], raising=False)
    from src.ingestion import prepared_index

    async def none(grids, *a, **k):
        return [], set()
    monkeypatch.setattr(prepared_index, "ingest_grids", none)
    await shelf.read_again(doc)
    assert shelf.tables() == {} and await shelf.store.load_all_schemas() == [] and shelf.registry.list_all() == []
    assert "table_row" not in {r[1] for r in shelf.rows()}


async def test_its_pictures_are_replaced(shelf):
    shelf.colors = ["red", "green"]
    doc = await shelf.load()
    old = await shelf.store.list_figures([doc.doc_id])
    shelf.colors = ["red", "blue", "white"]
    await shelf.read_again(doc)
    new = {f["figure_id"]: f for f in await shelf.store.list_figures([doc.doc_id])}
    assert sorted(new) == ["p1-fig-001", "p2-fig-001", "p3-fig-001"] and "blue" in new["p2-fig-001"]["description"]
    from src.figures.storage import FigureStore
    keys = {a["key"] for f in new.values() for a in f["assets"].values()}
    assert all(FigureStore().asset_path(doc.doc_id, key).is_file() for key in keys)
    files = {p.name for p in (shelf.folder / "figures").rglob("*.png")}
    assert files == keys, "Pictures nobody can open any more are deleted, and the hidden copy too"
    assert {a["key"] for f in old for a in f["assets"].values()} - keys


@pytest.mark.parametrize("problem", ["reading", "embedding", "table", "nothing found", "original changed", "swap"])
async def test_if_anything_fails_the_earlier_version_stays(shelf, monkeypatch, problem):
    shelf.colors = ["red"]
    doc = await shelf.load()
    before = await shelf.everything()
    if problem == "reading":
        async def broken(*a, **k):
            raise RuntimeError("The file could not be parsed")
        monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", broken)
    elif problem == "embedding":
        shelf.embedding_fails = True
    elif problem == "table":
        def broken(*a, **k):
            raise RuntimeError("The table could not be stored")
        monkeypatch.setattr("src.ingestion.tabular_ingest._ingest_one_clean_sheet", broken)
    elif problem == "nothing found":
        from src.ingestion.prepared import PreparedDocument, ParsedDocument

        async def empty(path, filename="", progress_cb=None, **overrides):
            return PreparedDocument(ParsedDocument(text="", filename=filename, doc_type="pdf"))
        monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", empty)
    elif problem == "original changed":
        [blob] = (shelf.folder / "originals" / doc.doc_id).iterdir()
        blob.chmod(0o600)
        blob.write_bytes(b"something else")
    else:
        def broken(*a, **k):
            raise RuntimeError("The disk is full")
        monkeypatch.setattr(shelf.vectors, "replace_document", broken)
    job = await shelf.read_again(doc)

    assert job.step == IngestStep.FAILED
    assert job.error.startswith("It could not be read again, so its earlier version stays in use.")
    assert await shelf.everything() == before


async def test_a_program_error_is_not_taken_for_a_deleted_document(shelf, monkeypatch):
    doc = await shelf.load()

    async def broken(*a, **k):
        raise KeyError("columns")
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", broken)
    job = await shelf.read_again(doc)
    assert job.error.startswith("It could not be read again, so its earlier version stays in use.")


async def test_an_unfinished_swap_says_so_and_reading_it_again_completes_it(shelf, monkeypatch):
    shelf.colors = ["red"]
    doc = await shelf.load()
    shelf.colors = ["blue"]

    async def full(*a, **k):
        raise OSError("The disk is full")
    with monkeypatch.context() as patch:
        patch.setattr(shelf.store, "update_document", full)
        job = await shelf.read_again(doc)
    assert job.error == "Only part of its content was replaced. Read it again to complete this. The disk is full"
    assert {r[0] for r in shelf.rows()} == {doc.doc_id}
    job = await shelf.read_again(doc)
    assert not job.error and len(shelf.tables()) == 1
    [figure] = await shelf.store.list_figures([doc.doc_id])
    assert figure["content_hash"] == "blue" and len(list((shelf.folder / "figures").rglob("*.png"))) == 1


async def test_a_shutdown_waits_for_the_swap_even_if_that_fails(shelf, monkeypatch):
    doc = await shelf.load()
    swapping = asyncio.Event()

    async def failing(*a, **k):
        swapping.set()
        await asyncio.sleep(0.3)
        raise service.PartlyReplaced("The disk is full")
    monkeypatch.setattr(service, "replace_document", failing)
    shelf.queue.enqueue_read_again(doc)
    await shelf.queue.start_worker(shelf.vectors, shelf.store)
    await asyncio.wait_for(swapping.wait(), 30)
    await asyncio.wait_for(shelf.queue.stop_worker(), 10)


async def test_people_find_the_earlier_version_until_the_new_one_is_ready(shelf):
    from src.retrieval.query_scope import resolve_query_scope
    doc = await shelf.load()
    seen = []

    async def look():
        scope = await resolve_query_scope(["ops"], shelf.store)
        seen.append((scope.doc_ids, shelf.rows(f"doc_id = '{doc.doc_id}'")))
    before = shelf.rows()
    shelf.during = look
    await shelf.read_again(doc)
    assert seen == [((doc.doc_id,), before)]


async def test_changes_made_while_it_is_read_are_kept(shelf):
    doc = await shelf.load()

    async def change():
        await service.save_dataset(shelf.store, shelf.vectors, shelf.registry, shelf.dataset.id, name="WAN", description="",
                                   groups=["engineering"], active=True)
        await shelf.store.update_document_category(doc.doc_id, "runbooks")
    shelf.during = change
    job = await shelf.read_again(doc)
    assert not job.error
    after = await shelf.store.get_document(doc.doc_id)
    assert (after.acl_groups, after.category, after.own_groups) == (["engineering"], "runbooks", False)
    assert {(r[5], r[6]) for r in shelf.rows()} == {(("engineering",), "runbooks")}
    assert [s.acl_groups for s in await shelf.store.load_all_schemas()] == [["engineering"]]
    assert [s.acl_groups for s in shelf.registry.list_all()] == [["engineering"]]


async def test_a_document_deleted_while_it_is_read_does_not_come_back(shelf):
    from src.ingestion.tabular_ingest import cleanup_spreadsheet_tables
    shelf.colors = ["red"]
    doc = await shelf.load()

    async def remove():
        await shelf.store.delete_document(doc.doc_id)
        shelf.vectors.delete_by_doc_id(doc.doc_id)
        await cleanup_spreadsheet_tables(doc.doc_id, shelf.store, shelf.registry)
    shelf.during = remove
    job = await shelf.read_again(doc)
    assert job.step == IngestStep.FAILED and "deleted" in job.error and "stays in use" not in job.error
    assert await shelf.everything() == ([], {}, [], [], [], [], [])


async def test_a_summary_that_could_not_be_written_does_not_erase_the_old_one(shelf):
    shelf.summary = {"summary": "Two uplinks for every branch.", "topics": ["uplinks"]}
    doc = await shelf.load()
    shelf.summary = {"summary": "", "topics": []}
    await shelf.read_again(doc)
    after = await shelf.store.get_document(doc.doc_id)
    assert after.summary == "Two uplinks for every branch." and after.metadata_tags["topics"] == ["uplinks"]
    assert [r for r in shelf.rows() if r[1] == "summary" and "Two uplinks" in r[4]]


async def test_a_picture_the_model_could_not_describe_keeps_its_earlier_description(shelf):
    shelf.colors = ["red", "green"]
    doc = await shelf.load()
    shelf.colors, shelf.describes = ["green", "blue"], False
    job = await shelf.read_again(doc)
    figures = {f["content_hash"]: f for f in await shelf.store.list_figures([doc.doc_id])}
    assert (figures["green"]["description"], figures["green"]["analysis_status"]) == ("A green drawing", "complete")
    assert figures["blue"]["analysis_status"] == "unavailable"
    passages = [r[4] for r in shelf.rows() if r[3] == "figure"]
    assert len(passages) == 2 and "A green drawing" in str(passages)
    assert job.step == IngestStep.COMPLETE and "1 stored figure(s) have no completed visual analysis" in job.progress


@pytest.mark.parametrize("in_graph", [0, 7])
async def test_the_graph_is_rebuilt_only_for_a_document_that_is_in_it(shelf, in_graph):
    doc = await shelf.load()
    shelf.in_graph = in_graph
    await shelf.read_again(doc)
    assert [(doc_id, options) for doc_id, _, options in shelf.graph] == (
        [(doc.doc_id, {"rebuild": True})] if in_graph else [])
    if in_graph:
        assert "keeps two uplinks" in shelf.graph[0][1]


async def test_the_queue_tells_what_is_new_and_not_what_was_known(shelf):
    shelf.notes = ["Page 1 has a shape that can't be drawn."]
    doc = await shelf.load()
    shelf.notes = ["Page 1 has a shape that can't be drawn.", "Page 2 could not be read."]
    job = await shelf.read_again(doc)
    assert job.progress == "Read again, and in use now. Page 2 could not be read."
    assert (await shelf.store.get_document(doc.doc_id)).metadata_tags["ingestion_warnings"] == shelf.notes


async def test_a_shutdown_while_the_graph_is_rebuilt_leaves_the_document(shelf, monkeypatch):
    doc = await shelf.load()
    shelf.in_graph = 7
    started = asyncio.Event()

    async def slow(*a, **k):
        started.set()
        await asyncio.sleep(60)
    monkeypatch.setattr("src.knowledge.graph_rag.insert_document", slow)
    reading = asyncio.create_task(shelf.read_again(doc))
    await asyncio.wait_for(started.wait(), 30)
    ready = shelf.rows()
    assert "keeps two uplinks" in str(ready)
    worker = next(t for t in asyncio.all_tasks() if "_worker_loop" in str(t.get_coro()))
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert shelf.rows() == ready and await shelf.store.get_document(doc.doc_id)
    assert shelf.tables()


async def test_asking_twice_reads_it_once(shelf):
    doc = await shelf.load()
    first = shelf.queue.enqueue_read_again(doc)
    assert shelf.queue.enqueue_read_again(doc) == first
    shelf.queue.fail_job(first, "x")
    assert shelf.queue.enqueue_read_again(doc) != first


async def test_only_documents_whose_original_was_kept_can_be_read_again(shelf, monkeypatch):
    doc = await shelf.load()
    assert OriginalStore().kept(doc.doc_id, doc.content_hash)
    assert not OriginalStore().kept(doc.doc_id, "0" * 64) and not OriginalStore().kept("other", doc.content_hash)
    assert not OriginalStore().kept(doc.doc_id, "")
    monkeypatch.setattr(settings, "source_originals_dir", "")
    assert not OriginalStore().kept(doc.doc_id, doc.content_hash)


async def test_uploading_a_file_that_is_already_there_says_what_to_do(shelf):
    doc = await shelf.load()
    path = shelf.folder / "again.pdf"
    path.write_bytes(make_pdf(GUIDE, spaces=False))
    job = shelf.queue.get_job(shelf.queue.enqueue("again.pdf", str(path), ["ops"], "sam", build_graph=False))
    await shelf.queue._process_job(job, shelf.vectors, shelf.store)
    assert "Duplicate" in job.error and doc.filename in job.error and '"Read again"' in job.error


async def test_other_documents_are_left_alone(shelf):
    doc = await shelf.load()
    shelf.vectors.upsert(["Another document"], [[1., 0., 0.]], [ChunkMetadata(
        doc_id="other", filename="other.pdf", doc_type="pdf", chunk_index=0, start_char=0, acl_groups=["lab"])])
    before = shelf.rows("doc_id = 'other'")
    await shelf.read_again(doc)
    assert shelf.rows("doc_id = 'other'") == before and len(before) == 1
