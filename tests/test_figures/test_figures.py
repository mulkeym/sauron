import base64
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image, ImageDraw

from src.config import settings
from src.db.metadata import MetadataStore
from src.figures import service, storage
from src.ingestion.figure_extract import ImageRegion, FigureRecord, ImageKind


def png():
    image = Image.new("RGB", (900, 500), "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((80, 80, 450, 450), outline="blue", width=4)
    draw.ellipse((300, 80, 670, 450), outline="red", width=4)
    draw.text((180, 240), "BRANCH A", fill="black")
    draw.text((500, 240), "BRANCH B", fill="black")
    result = io.BytesIO()
    image.save(result, "PNG")
    return result.getvalue()


@pytest.fixture
def figures_root(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "FIGURE_ROOT", tmp_path / "figures")
    monkeypatch.setattr(settings, "figure_store_enabled", True)
    return tmp_path / "figures"


def staged_record(tmp_path, figure_id="p1-fig-001"):
    source = tmp_path / "worker" / "figures"
    region = ImageRegion(0, 0, png(), 900, 500, figure_id=figure_id, caption="Branch overlap")
    with storage.extraction_assets(source):
        assets = storage.save_region(region)
    record = FigureRecord(figure_id, "Branch A and B overlap in a Venn diagram", "other", page=0, caption=region.caption, assets=assets)
    return storage.FigureStore().handoff(source), record


async def populated(tmp_path):
    ms = MetadataStore("sqlite+aiosqlite:///" + str(tmp_path / "metadata.db"))
    await ms.init()
    staging, record = staged_record(tmp_path)
    details = storage.FigureStore().publish("doc-1", [record], staging)
    await ms.put_figures("doc-1", details)
    await ms.add_document("doc-1", "topology.pdf", "pdf", ["network"], 1, "tester", content_hash="source-v1")
    storage.FigureStore().discard(staging)
    return ms, record


def test_png_handoff_hash_dedup_and_restart(tmp_path, figures_root):
    staging, record = staged_record(tmp_path)
    record2 = FigureRecord("p2-fig-001", "Same image on page two", "other", page=1, assets=record.assets)
    details = storage.FigureStore().publish("doc-1", [record, record2], staging)
    storage.FigureStore().discard(staging)
    assert len(details) == 2
    keys = {a["key"] for a in record.assets.values()}
    assert len(list((figures_root / "doc-1").glob("*.png"))) == len(keys)
    for asset in record.assets.values():
        path = storage.FigureStore().asset_path("doc-1", asset["key"])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == asset["sha256"]
        assert Image.open(path).size == (900, 500)
    assert not Path(staging).exists()


def test_handoff_rejects_symlinks_and_hash_tampering(tmp_path, figures_root):
    directory = tmp_path / "bad"
    directory.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(png())
    link = directory / ("a" * 64 + ".png")
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        storage.FigureStore().handoff(directory)
    link.unlink()
    link.write_bytes(png())
    with pytest.raises(ValueError, match="hash"):
        storage.FigureStore().handoff(directory)
    assert not list((figures_root / ".staging").iterdir())
    with pytest.raises(ValueError):
        storage.FigureStore().asset_path("../escape", "a" * 64 + ".png")


def test_retains_image_when_vision_fails(tmp_path, figures_root, monkeypatch):
    import src.ingestion.figure_extract as f
    monkeypatch.setattr(settings, "figure_ocr_first", False)
    monkeypatch.setattr(f, "classify_region", lambda _: ImageKind.NETWORK)
    monkeypatch.setattr(f, "run_strategy", MagicMock(side_effect=RuntimeError("vision unavailable")))
    region = ImageRegion(0, 0, png(), 900, 500, figure_id="f1", caption="Branch Venn")
    with storage.extraction_assets(tmp_path / "worker"):
        result = f.process_image_regions([region])
    assert result.figure_records[0].assets["preview"]
    assert result.figure_records[0].analysis_status == "unavailable"
    assert "Branch Venn" in result.figure_records[0].retrieval_text()


def test_vector_venn_on_text_heavy_pdf_is_rendered(tmp_path, monkeypatch):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    from src.ingestion.figure_extract import extract_image_regions
    path = tmp_path / "venn.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(612, 792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    # Two closed curved paths overlap, alongside substantial digital text.
    stream.set_data(b"BT /F1 12 Tf 50 750 Td (Branch overlap Venn diagram with enough digital text to exceed the sparse threshold.) Tj ET "
                    b"100 400 m 100 250 350 250 350 400 c 350 550 100 550 100 400 c S "
                    b"250 400 m 250 250 500 250 500 400 c 500 550 250 550 250 400 c S")
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)
    monkeypatch.setattr(settings, "figure_render_vector_pages", True)
    regions = extract_image_regions(path)
    assert any(r.source == "page_render" and r.image_bytes.startswith(storage.PNG) for r in regions)
    monkeypatch.setattr(settings, "figure_render_vector_pages", False)
    assert extract_image_regions(path) == []


@pytest.mark.asyncio
async def test_acl_rechecked_for_bytes_cache_and_deletion(tmp_path, figures_root):
    ms, record = await populated(tmp_path)
    try:
        raw, ref = await service.image_bytes("doc-1", record.figure_id, ["network"], ms)
        assert raw.startswith(storage.PNG)
        assert ref["page"] == 1
        citation = {"doc_id": "doc-1", "figure_id": record.figure_id, "evidence_id": "E1"}
        assert await service.answer_images("Topology", [citation], ["network"], ms)
        with pytest.raises(FileNotFoundError):
            await service.image_bytes("doc-1", record.figure_id, ["finance"], ms)
        await ms.update_document("doc-1", acl_groups=["finance"])
        assert await service.answer_images("Topology", [citation], ["network"], ms) == []
        await ms.delete_document("doc-1")
        assert await ms.get_figure("doc-1", record.figure_id) is None
        assert not (figures_root / "doc-1").exists()
        with pytest.raises(FileNotFoundError):
            await service.image_bytes("doc-1", record.figure_id, ["ALL"], ms)
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_pending_assets_are_not_retrievable(tmp_path, figures_root):
    ms = MetadataStore("sqlite+aiosqlite:///" + str(tmp_path / "metadata.db"))
    await ms.init()
    staging, record = staged_record(tmp_path)
    try:
        records = storage.FigureStore().publish("pending", [record], staging)
        await ms.put_figures("pending", records)
        with pytest.raises(FileNotFoundError):
            await service.image_bytes("pending", record.figure_id, ["ALL"], ms)
        await storage.FigureStore().reconcile(ms)
        assert not (figures_root / "pending").exists()
        assert not Path(staging).exists()
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_native_mcp_image_roundtrip(tmp_path, figures_root):
    from fastmcp import FastMCP, Client
    ms, record = await populated(tmp_path)
    try:
        doc, fig = await service.authorized_figure("doc-1", record.figure_id, ["network"], ms)
        ref = service.reference(doc, fig)
        server = FastMCP("diagram-test")
        @server.tool()
        async def diagram():
            return await service.mcp_result({"answer": "Source Venn diagram", "images": [ref]}, ["network"], ms)
        async with Client(server) as client:
            result = await client.call_tool("diagram")
        assert [b.type for b in result.content] == ["text", "image"]
        assert base64.b64decode(result.content[1].data).startswith(storage.PNG)
        assert "base64" not in result.content[0].text
        metadata = json.loads(result.content[0].text)
        assert metadata["images"][0]["figure_id"] == record.figure_id
        assert result.structured_content["answer"] == "Source Venn diagram"
        await ms.update_document("doc-1", acl_groups=["finance"])
        result = await service.mcp_result({"images": [ref]}, ["network"], ms)
        assert len(result.content) == 1
        assert result.structured_content["images"] == []
        assert result.structured_content["warnings"]
    finally:
        await ms.engine.dispose()


def test_figure_filter_precedes_top_k(tmp_path, monkeypatch):
    from src.retrieval.vector_store import VectorStore
    from src.retrieval.models import ChunkMetadata
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    store = VectorStore()
    text_meta = [ChunkMetadata(doc_id="d", filename="d.pdf", doc_type="pdf", chunk_index=i, start_char=0, acl_groups=["network"]) for i in range(25)]
    figure = text_meta[0].model_copy(update={"content_type": "figure", "figure_id": "f1", "figure_kind": "network", "chunk_index": 26})
    store.upsert(["Topology prose"] * 25 + ["Branch topology diagram"], [[1., 0., 0.]] * 25 + [[.8, .2, 0.]], text_meta + [figure])
    results = store.search_figures([1., 0., 0.], "topology", ["network"], ["d"], top_k=1)
    assert len(results) == 1
    assert results[0].metadata.figure_id == "f1"
    assert store.search_figures([1., 0., 0.], "topology", ["finance"], ["d"], top_k=1) == []


@pytest.mark.asyncio
async def test_asset_only_changes_invalidate_query_scope(tmp_path, figures_root, monkeypatch):
    from src.retrieval.query_scope import resolve_query_scope
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "no-index"))
    ms, record = await populated(tmp_path)
    try:
        before = await resolve_query_scope(["network"], ms)
        await ms.put_figures("doc-1", [])
        after = await resolve_query_scope(["network"], ms)
        assert before.doc_ids == after.doc_ids
        assert before.revision != after.revision
    finally:
        await ms.engine.dispose()


def test_policy_and_resource_limits(tmp_path, figures_root, monkeypatch):
    monkeypatch.setattr(settings, "answer_images", "auto")
    monkeypatch.setattr(settings, "answer_max_images", 2)
    assert service.image_policy("topology", {"config": {"images": "off"}}) == 0
    assert service.image_policy("deployment", {"config": {"images": "requested"}}) == 0
    assert service.image_policy("show topology", {"config": {"images": "requested", "max_images": 1}}) == 1
    monkeypatch.setattr(settings, "figure_max_pixels", 10000)
    with storage.extraction_assets(tmp_path / "worker"):
        with pytest.raises(ValueError, match="pixel"):
            storage.save_region(ImageRegion(0, 0, png(), 900, 500))


@pytest.mark.asyncio
async def test_actual_worker_transfers_png_before_cleanup(tmp_path, figures_root, monkeypatch):
    import sys
    from docx import Document
    from docx.shared import Inches
    from src.ingestion import extraction_worker
    from src.ingestion.isolation import extract_in_worker
    from src.ingestion.prepared_index import index_prepared
    source = tmp_path / "network.docx"
    image = tmp_path / "figure.png"
    image.write_bytes(png())
    doc = Document()
    doc.add_heading("Branch overlap", 1)
    doc.add_picture(str(image), width=Inches(4))
    doc.save(str(source))
    monkeypatch.setattr(settings, "extraction_work_dir", str(tmp_path / "extraction"))
    monkeypatch.setattr(settings, "figure_ocr_first", False)
    real = extraction_worker.run_task
    async def run(task_dir):
        script = (
            "from pathlib import Path; import src.ingestion.figure_extract as f; "
            "from src.ingestion.extraction_worker import child; "
            "f.classify_region=lambda r: f.ImageKind.NETWORK; "
            "f.run_strategy=lambda r: ([], [f.ProseBlock('Branch network diagram', r.page)]); "
            f"child(Path({str(task_dir)!r}))"
        )
        await real(task_dir, command=[sys.executable, "-c", script])
    monkeypatch.setattr(extraction_worker, "run_task", run)
    result = await extract_in_worker(source, "network.docx")
    assert not list(Path(settings.extraction_work_dir).iterdir())
    assert Path(result.figure_staging).is_dir()
    assert result.office.figures[0].assets
    serialized = json.dumps(__import__('src.ingestion.prepared', fromlist=['encode_prepared']).encode_prepared(result))
    assert "base64" not in serialized
    ms = MetadataStore("sqlite+aiosqlite:///" + str(tmp_path / "worker.db"))
    await ms.init()
    try:
        await index_prepared(result, "worker-doc", ["network"], "", MagicMock(), ms)
        await ms.add_document("worker-doc", "network.docx", "docx", ["network"], 1, "test")
        storage.FigureStore().discard(result.figure_staging)
        raw, _ = await service.image_bytes("worker-doc", result.office.figures[0].figure_id, ["network"], ms)
        assert raw.startswith(storage.PNG)
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_backfill_preserves_document_and_rolls_back_failure(tmp_path, figures_root, monkeypatch):
    from src.figures.backfill import backfill_figures
    from src.ingestion.prepared import PreparedDocument
    from src.ingestion.parser import ParsedDocument
    from src.ingestion.figure_extract import OfficeFigureResult
    from src.retrieval.vector_store import VectorStore
    from src.retrieval.models import ChunkMetadata
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    ms = MetadataStore("sqlite+aiosqlite:///" + str(tmp_path / "backfill.db"))
    await ms.init()
    source = tmp_path / "original.docx"
    source.write_bytes(b"same original bytes")
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    await ms.add_document("doc-1", source.name, "docx", ["network"], 2, "owner", content_hash=checksum)
    vectors = VectorStore()
    text_meta = ChunkMetadata(doc_id="doc-1", filename=source.name, doc_type="docx", chunk_index=0, start_char=0, acl_groups=["network"])
    old_fig = text_meta.model_copy(update={"chunk_index": 1, "figure_id": "f1", "content_type": "figure"})
    vectors.upsert(["preserved text", "old diagram description"], [[1.,0.,0.]] * 2, [text_meta, old_fig])
    async def extract(*args):
        staging, record = staged_record(tmp_path, "f1")
        return PreparedDocument(ParsedDocument(source.name, "docx", "preserved text"), office=OfficeFigureResult("text", figures=[record]), figure_staging=staging)
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", extract)
    monkeypatch.setattr("src.ingestion.embedder.embed_texts", lambda texts: [[1.,0.,0.]] * len(texts))
    real_put = ms.put_figures
    monkeypatch.setattr(ms, "put_figures", AsyncMock(side_effect=RuntimeError("db full")))
    try:
        with pytest.raises(RuntimeError, match="db full"):
            await backfill_figures("doc-1", source, ms, vectors)
        chunks = vectors.get_chunks_by_doc("doc-1")
        assert len(chunks) == 2
        assert {c.text for c in chunks} == {"preserved text", "old diagram description"}
        assert not list((figures_root / ".staging").iterdir())
        assert not (figures_root / "doc-1").exists()
        monkeypatch.setattr(ms, "put_figures", real_put)
        result = await backfill_figures("doc-1", source, ms, vectors)
        assert result["stored"] == 1
        assert (await ms.get_document("doc-1")).acl_groups == ["network"]
        assert (await ms.get_document("doc-1")).uploaded_by == "owner"
        chunks = vectors.get_chunks_by_doc("doc-1")
        assert len(chunks) == 2
        assert "preserved text" in [c.text for c in chunks]
        assert await ms.get_figure("doc-1", "stored-f1")
        with pytest.raises(ValueError, match="already has"):
            await backfill_figures("doc-1", source, ms, vectors)
        source.write_bytes(b"different")
        with pytest.raises(ValueError, match="differs"):
            await backfill_figures("doc-1", source, ms, vectors)
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_http_authorization_and_admin_page(tmp_path, figures_root, monkeypatch):
    import httpx
    from src.main import app
    from src.auth.jwt import create_token
    from src.auth.models import UserContext
    from src.api import routes_ingest
    from src.admin import routes as admin
    ms, record = await populated(tmp_path)
    monkeypatch.setattr(routes_ingest, "_metadata_store", ms)
    path = f"/api/v1/documents/doc-1/figures/{record.figure_id}/content"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(path)).status_code == 403
            # Native endpoint requires a user token as well as a valid app key.
            assert (await client.get(path, headers={"X-API-Key": "test-key-1"})).status_code == 401
            token = create_token("tester", ["network"])
            response = await client.get(path, headers={"X-API-Key": "test-key-1", "Authorization": "Bearer " + token})
            assert response.status_code == 200
            assert response.content.startswith(storage.PNG)
            assert response.headers["cache-control"] == "private, no-store"
            denied = create_token("finance", ["finance"])
            assert (await client.get(path, headers={"X-API-Key": "test-key-1", "Authorization": "Bearer " + denied})).status_code == 404
            assert (await client.get('/admin/api/figure-documents/doc-1/figures/' + record.figure_id + '/content')).status_code == 401
            monkeypatch.setattr(admin, "_is_authenticated", lambda _: True)
            page = await client.get('/admin/diagrams')
            assert page.status_code == 200
            assert 'diagram-search' in page.text
            response = await client.get('/admin/api/figure-documents/doc-1/figures/' + record.figure_id + '/content')
            assert response.content.startswith(storage.PNG)
            # Only the admin pages show the pictures of a dataset that is off.
            hidden = await ms.add_dataset("Off", "off")
            await ms.update_document("doc-1", dataset_id=hidden.id)
            monkeypatch.setattr(ms, "off_dataset_ids", AsyncMock(return_value={hidden.id}))
            assert (await client.get(path, headers={"X-API-Key": "test-key-1", "Authorization": "Bearer " + token})).status_code == 404
            assert (await client.get('/admin/api/figure-documents/doc-1/figures/' + record.figure_id + '/content')).status_code == 200
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_mcp_payload_budget_does_not_claim_omitted_image(tmp_path, figures_root, monkeypatch):
    ms, record = await populated(tmp_path)
    try:
        doc, fig = await service.authorized_figure("doc-1", record.figure_id, ["network"], ms)
        ref = service.reference(doc, fig)
        monkeypatch.setattr(settings, "figure_mcp_max_mb", 0)
        result = await service.mcp_result({"answer": "text survives", "images": [ref]}, ["network"], ms)
        assert len(result.content) == 1
        assert result.structured_content["images"] == []
        assert "limit" in result.structured_content["warnings"][0]
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_backup_restores_png_and_committed_metadata_without_staging(tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    import tarfile
    from src.admin import routes
    from src.ingestion.queue import ingest_queue

    monkeypatch.chdir(tmp_path)
    (tmp_path / 'data/figures/doc-1').mkdir(parents=True)
    (tmp_path / 'data/figures/doc-1/test.png').write_bytes(png())
    (tmp_path / 'data/figures/.staging/pending').mkdir(parents=True)
    (tmp_path / 'data/figures/.staging/pending/partial.png').write_bytes(b'partial')
    (tmp_path / 'data/extraction/job').mkdir(parents=True)
    (tmp_path / 'data/extraction/job/source.pdf').write_bytes(b'temporary')
    source = sqlite3.connect('data/metadata.db')
    source.execute('PRAGMA journal_mode=WAL')
    source.execute('CREATE TABLE figures (id TEXT)')
    source.execute("INSERT INTO figures VALUES ('doc-1')")
    source.commit()
    monkeypatch.setattr(routes, '_backup_status', {'state': 'idle', 'message': ''})
    monkeypatch.setattr(ingest_queue, 'has_active_jobs', lambda: False)
    monkeypatch.setattr(storage, '_active_writes', 0)
    try:
        result = await routes.create_backup()
        assert result.status_code == 200
        await asyncio.sleep(0)
        assert routes._backup_status['state'] == 'done', routes._backup_status
        archive_path = next((tmp_path / 'backups').glob('*.tar.gz'))
        restored = tmp_path / 'restored'
        with tarfile.open(archive_path) as archive:
            names = archive.getnames()
            assert not any('.staging' in n or 'extraction' in n or n.endswith(('-wal', '-shm')) for n in names)
            for name in ('data/figures/doc-1/test.png', 'data/metadata.db'):
                destination = restored / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(archive.extractfile(name).read())
        assert (restored / 'data/figures/doc-1/test.png').read_bytes() == png()
        with sqlite3.connect(restored / 'data/metadata.db') as restored_db:
            assert restored_db.execute('SELECT id FROM figures').fetchall() == [('doc-1',)]
    finally:
        source.close()


@pytest.mark.asyncio
async def test_cancelled_publication_finishes_before_cleanup(tmp_path, figures_root, monkeypatch):
    import asyncio
    import threading
    store = storage.FigureStore()
    entered, release = threading.Event(), threading.Event()
    finished = []
    def copying(*args):
        entered.set()
        release.wait(timeout=5)
        finished.append(True)
        return []
    monkeypatch.setattr(store, 'publish', copying)
    task = asyncio.create_task(store.publish_async('doc-1', [], 'unused'))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [True]


@pytest.mark.asyncio
async def test_pdf_table_failure_preserves_figure_publication(tmp_path, figures_root, monkeypatch):
    from src.ingestion import prepared_index
    staging, record = staged_record(tmp_path)
    prepared = SimpleNamespace(parsed=SimpleNamespace(doc_type='pdf', filename='source.pdf'),
        warnings=[], figure_staging=staging,
        pdf=SimpleNamespace(table_grids=[], prose_blocks=[], figure_records=[record]))
    monkeypatch.setattr(prepared_index, 'ingest_grids', AsyncMock(side_effect=RuntimeError('table failed')))
    ms = SimpleNamespace(put_figures=AsyncMock())
    _, _, records = await prepared_index.index_prepared(prepared, 'doc-1', ['network'], '', None, ms)
    assert records == [record]
    ms.put_figures.assert_awaited_once()
    assert (figures_root / 'doc-1' / record.assets['preview']['key']).exists()


@pytest.mark.asyncio
async def test_figure_search_uses_current_document_acl(tmp_path, figures_root, monkeypatch):
    from src.retrieval.vector_store import VectorStore
    from src.retrieval.models import ChunkMetadata
    from src.ingestion import embedder
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    monkeypatch.setattr(embedder, "embed_query", lambda _: [1., 0., 0.])
    ms, record = await populated(tmp_path)
    vs = VectorStore()
    meta = ChunkMetadata(doc_id="doc-1", filename="topology.pdf", doc_type="pdf",
                         chunk_index=0, start_char=0, acl_groups=["network"],
                         content_type="figure", figure_id=record.figure_id)
    vs.upsert(["Branch topology diagram"], [[1., 0., 0.]], [meta])
    try:
        await ms.update_document("doc-1", acl_groups=["engineering"])
        result = await service.search_diagrams("topology", ["engineering"], vs, ms)
        assert len(result) == 1 and result[0]["figure_id"] == record.figure_id
        assert await service.search_diagrams("topology", ["network"], vs, ms) == []
        assert await service.search_chunks("topology", ["engineering"], vs, ms, allowed_doc_ids=[]) == []
        assert vs.search_figures([1., 0., 0.], "topology", ["engineering"], ["doc-1"], authorized_doc_ids=[]) == []
        assert vs.search_figures([1., 0., 0.], "topology", ["engineering"], ["doc-1"], authorized_doc_ids=["other"]) == []
        assert vs.search_figures([1., 0., 0.], "topology", [], ["doc-1"], authorized_doc_ids=["doc-1"]) == []
    finally:
        await ms.engine.dispose()


async def drawn_pages(tmp_path, *pages, doc_type="vsdx", source="visio_page_render"):
    """A drawing with a stored picture of each page given, counted from 1."""
    ms = MetadataStore("sqlite+aiosqlite:///" + str(tmp_path / "metadata.db"))
    await ms.init()
    staging, record = staged_record(tmp_path)
    records = [FigureRecord(f"visio-page-{n}", f"Page {n}", "diagram", page=n - 1, caption=f"Site {n}",
                            source=source, assets=record.assets) for n in pages]
    await ms.put_figures("doc-1", storage.FigureStore().publish("doc-1", records, staging))
    await ms.add_document("doc-1", f"topology.{doc_type}", doc_type, ["network"], 1, "tester", content_hash="source-v1")
    storage.FigureStore().discard(staging)
    return ms


def text_citation(evidence_id, page, page_end=None, **changes):
    return {"doc_id": "doc-1", "doc_type": "vsdx", "figure_id": None, "evidence_id": evidence_id,
            "page": page, "page_end": page_end or page, **changes}


def fits(monkeypatch, **scores):
    """Make each page picture fit any question this well, from 0 to 1. Pages not named fit fully."""
    from src.ingestion import embedder
    asked = []

    def embed(texts, mode="passage", batch_size=0):
        asked.append((mode, list(texts)))
        cosines = [1.0 if mode == "query" else next((s for name, s in scores.items() if f"Site {name[1:]}\n" in t), 1.0)
                   for t in texts]
        return [[c, (1 - c * c) ** 0.5] for c in cosines]

    monkeypatch.setattr(embedder, "embed_texts", embed)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("cited, shown", [
    ([7, 1, 5], [1, 5]),  # the best two, in order of fit and not in the order they were cited
    ([7, 1], [1]),  # there is room for a second picture, but it has little to do with the question
    ([7, 8], [7, 8]),  # equally good pictures are all kept, however low they score
    ([7], [7]),
])
async def test_the_pictures_that_fit_the_question_best_are_shown(tmp_path, figures_root, monkeypatch, cited, shown):
    fits(monkeypatch, p1=0.55, p5=0.46, p7=0.38, p8=0.34)
    ms = await drawn_pages(tmp_path, 1, 5, 7, 8)
    try:
        citations = [{**text_citation(f"E{n}", n), "figure_id": f"visio-page-{n}"} for n in cited]
        images = await service.answer_images("Explain it, with pictures", citations, ["network"], ms)
        assert [i["page"] for i in images] == shown
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_pictures_keep_the_cited_order_when_they_cannot_be_compared(tmp_path, figures_root, monkeypatch):
    from src.ingestion import embedder
    monkeypatch.setattr(embedder, "embed_texts", MagicMock(side_effect=RuntimeError("search model unavailable")))
    ms = await drawn_pages(tmp_path, 1, 5, 7)
    try:
        images = await service.answer_images("Topology", [text_citation(f"E{n}", n) for n in (7, 1, 5)], ["network"], ms)
        assert [i["page"] for i in images] == [7, 1]
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_only_pictures_the_person_may_open_are_compared(tmp_path, figures_root, monkeypatch):
    asked = fits(monkeypatch)
    ms = await drawn_pages(tmp_path, 1, 5)
    try:
        citations = [text_citation("E1", 1), text_citation("E5", 5)]
        assert await service.answer_images("Topology", citations, ["finance"], ms) == []
        assert asked == []
        assert len(await service.answer_images("Topology", citations, ["network"], ms)) == 2
        assert sorted(t for mode, texts in asked if mode != "query" for t in texts) == ["Site 1\nPage 1", "Site 5\nPage 5"]
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_citing_the_text_of_a_drawn_page_shows_that_page(tmp_path, figures_root, monkeypatch):
    fits(monkeypatch)
    ms = await drawn_pages(tmp_path, 2, 3, 4)
    try:
        async def shown(*citations, groups=("network",)):
            images = await service.answer_images("Topology", list(citations), list(groups), ms)
            return [(i["page"], i["evidence_ids"]) for i in images]
        assert await shown(text_citation("E1", 3)) == [(3, ["E1"])]
        assert await shown(text_citation("E1", 3), text_citation("E2", 3)) == [(3, ["E1", "E2"])]
        assert await shown(text_citation("E1", 2, 3)) == [(2, ["E1"]), (3, ["E1"])]
        # A page the answer names by its picture comes first.
        figure = {**text_citation("E2", 4), "figure_id": "visio-page-4"}
        assert await shown(text_citation("E1", 3), figure, text_citation("E3", 4)) == [(4, ["E2", "E3"]), (3, ["E1"])]
        # No picture was stored, the page isn't known, or it could be any of several.
        assert await shown(text_citation("E1", 1), text_citation("E2", None), text_citation("E3", 2, 4)) == []
        assert await shown(text_citation("E1", 3), groups=["finance"]) == []
        records = [{**f, "description": UPLINKS} for f in await ms.list_figures(["doc-1"])]
        monkeypatch.setattr(ms, "list_figures", AsyncMock(return_value=records))
        assert await shown(text_citation("E1", 2, 4, snippet=UPLINKS)) == []  # whatever words the pages share
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_citing_the_text_of_a_pdf_page_does_not_show_every_picture_on_it(tmp_path, figures_root):
    ms = await drawn_pages(tmp_path, 3, doc_type="pdf", source="embedded")
    try:
        assert await service.answer_images("Topology", [text_citation("E1", 3, doc_type="pdf")], ["network"], ms) == []
    finally:
        await ms.engine.dispose()


UPLINKS = """[Figure p3-fig-001 — network]
Caption: Figure 2: Uplinks
Components:
- Hub router in the middle, two branch routers below it
- Branch A --(blue line, "10G")--> Hub router
Notes:
- No addresses or port numbers are shown in this figure
[/Figure]"""
ICON = "[Figure p3-fig-002 — illustration]\n- A small gray map icon with a dotted route on it\n[/Figure]"


async def described(tmp_path, *pictures, doc_type="pdf"):
    """A document with a stored picture for each (name, place, caption, description), counted from 1."""
    ms = MetadataStore("sqlite+aiosqlite:///" + str(tmp_path / "metadata.db"))
    await ms.init()
    staging, record = staged_record(tmp_path)
    records = [FigureRecord(name, description, "diagram", caption=caption, source="embedded", assets=record.assets,
                            **{key: n - 1 for key, n in place.items()}) for name, place, caption, description in pictures]
    await ms.put_figures("doc-1", storage.FigureStore().publish("doc-1", records, staging))
    await ms.add_document("doc-1", f"guide.{doc_type}", doc_type, ["network"], 1, "tester", content_hash="source-v1")
    storage.FigureStore().discard(staging)
    return ms


@pytest.fixture
def fitting(monkeypatch):
    """Make pictures fit the question as given by a word of their description, from 0 to 1. Others fit fully."""
    from src.api import routes_ingest
    from src.config import settings
    monkeypatch.setattr(settings, "rerank_final_enabled", True)
    scores = {}

    def fit(question, texts):
        return [next((s for word, s in scores.items() if word in text), 1.0) for text in texts]
    monkeypatch.setattr(routes_ingest, "get_vector_store", lambda: SimpleNamespace(fit=fit))
    return scores


async def shown(ms, *citations, question="Which routers are connected to the hub?", groups=("network",)):
    images = await service.answer_images(question, list(citations), list(groups), ms)
    return [(i["figure_id"], i["evidence_ids"]) for i in images]


def cited_text(evidence_id, snippet, page=3, **changes):
    return text_citation(evidence_id, page, doc_type="pdf", snippet=snippet, **changes)


@pytest.mark.asyncio
@pytest.mark.parametrize("snippet", [
    "Every branch has one uplink.\n\n" + UPLINKS,  # a passage with all of it
    "Every branch has one uplink.\n\n" + UPLINKS[:150],  # the first part, which names the picture
    "Document: guide.pdf\n\n" + UPLINKS[-120:]])  # a later part, which doesn't
async def test_citing_page_text_that_describes_a_picture_shows_it(tmp_path, figures_root, monkeypatch, fitting, snippet):
    fits(monkeypatch)
    ms = await described(tmp_path, ("p3-fig-001", {"page": 3}, "Figure 2: Uplinks", UPLINKS),
                         ("p3-fig-002", {"page": 3}, "", ICON), ("p9-fig-001", {"page": 9}, "Figure 2: Uplinks", UPLINKS))
    try:
        assert await shown(ms, cited_text("E1", snippet)) == [("p3-fig-001", ["E1"])]
        assert await shown(ms, cited_text("E1", snippet, page=2, page_end=3)) == [("p3-fig-001", ["E1"])]
        assert await shown(ms, cited_text("E1", snippet), groups=["finance"]) == []
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("snippet", [
    "The hub router is in the middle. Figure 2: Uplinks shows the branch routers below it.",
    "Components:\nNotes:\n[/Figure]", ""])  # words that any description can have
async def test_citing_other_text_of_the_page_shows_no_picture(tmp_path, figures_root, monkeypatch, fitting, snippet):
    fits(monkeypatch)
    ms = await described(tmp_path, ("p3-fig-001", {"page": 3}, "Figure 2: Uplinks", UPLINKS))
    try:
        assert await shown(ms, cited_text("E1", snippet)) == []
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_type, place, page", [("docx", {}, None), ("pptx", {"slide": 3}, None), ("pptx", {"slide": 3}, 3)])
async def test_word_and_powerpoint_text_that_describes_a_picture_shows_it(
        tmp_path, figures_root, monkeypatch, fitting, doc_type, place, page):
    fits(monkeypatch)
    ms = await described(tmp_path, ("fig-001", place, "", UPLINKS), doc_type=doc_type)
    try:
        assert await shown(ms, {**cited_text("E1", UPLINKS), "page": page, "page_end": page, "doc_type": doc_type}) == [("fig-001", ["E1"])]
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_a_described_picture_is_only_shown_when_it_fits_the_question(tmp_path, figures_root, monkeypatch, fitting):
    fits(monkeypatch)
    ms = await described(tmp_path, ("p3-fig-001", {"page": 3}, "Figure 2: Uplinks", UPLINKS), ("p3-fig-002", {"page": 3}, "", ICON))
    try:
        both = cited_text("E1", f"{UPLINKS}\n\n{ICON}")
        fitting["map icon"] = 0.002
        assert await shown(ms, both) == [("p3-fig-001", ["E1"])]
        fitting["Hub router"] = 0.002
        assert await shown(ms, both) == []
        # A picture the answer cites itself is shown as before, however low it scores.
        icon = {**text_citation("E2", 3), "figure_id": "p3-fig-002", "doc_type": "pdf"}
        assert await shown(ms, both, icon) == [("p3-fig-002", ["E2"])]
        # Without the reranker nothing tells whether a described one belongs.
        fitting.clear()
        assert await shown(ms, both, icon) == [("p3-fig-002", ["E2"]), ("p3-fig-001", ["E1"])]
        monkeypatch.setattr(settings, "rerank_final_enabled", False)
        assert await shown(ms, both, icon) == [("p3-fig-002", ["E2"])]
    finally:
        await ms.engine.dispose()


@pytest.mark.asyncio
async def test_a_picture_cited_itself_stays_beside_that_citation(tmp_path, figures_root, monkeypatch, fitting):
    fits(monkeypatch)
    ms = await described(tmp_path, ("p3-fig-001", {"page": 3}, "Figure 2: Uplinks", UPLINKS))
    try:
        itself = {**text_citation("E2", 3), "figure_id": "p3-fig-001", "doc_type": "pdf"}
        assert await shown(ms, cited_text("E1", UPLINKS), itself) == [("p3-fig-001", ["E2"])]
    finally:
        await ms.engine.dispose()
