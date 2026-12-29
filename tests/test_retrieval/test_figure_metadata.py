from __future__ import annotations

import lancedb
import pyarrow as pa

from src.config import settings
from src.retrieval.models import ChunkMetadata
from src.retrieval.vector_store import VectorStore


def _old_schema() -> pa.Schema:
    return pa.schema([
        pa.field("id", pa.string()),
        pa.field("text", pa.string()),
        pa.field("vector", pa.list_(pa.float32(), 3)),
        pa.field("doc_id", pa.string()),
        pa.field("filename", pa.string()),
        pa.field("doc_type", pa.string()),
        pa.field("chunk_index", pa.int32()),
        pa.field("start_char", pa.int32()),
        pa.field("acl_groups", pa.list_(pa.string())),
        pa.field("category", pa.string()),
        pa.field("chunk_size_tier", pa.string()),
        pa.field("page", pa.int32()),
        pa.field("speaker", pa.string()),
        pa.field("utterance_type", pa.string()),
    ])


def test_every_passage_of_a_long_document_can_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    monkeypatch.setattr(settings, "lancedb_table_name", "chunks")
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    lancedb.connect(settings.lancedb_path).create_table("chunks", schema=_old_schema())
    store = VectorStore()
    metas = [ChunkMetadata(doc_id="guide", filename="guide.pdf", doc_type="pdf", chunk_index=i, start_char=i,
                           acl_groups=["ALL"], chunk_size_tier="large") for i in range(230)]
    store.upsert([f"passage {i}" for i in range(230)], [[0.1, 0.2, 0.3]] * 230, metas)
    assert len(store.get_chunks_by_doc("guide", tier="large")) == 200
    chunks = store.get_chunks_by_doc("guide", None, "large")
    assert [c.metadata.chunk_index for c in chunks] == list(range(230))


def test_existing_vector_table_migrates_and_round_trips_figure_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    monkeypatch.setattr(settings, "lancedb_table_name", "chunks")
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    db = lancedb.connect(settings.lancedb_path)
    db.create_table("chunks", schema=_old_schema())

    store = VectorStore()
    assert "figure_id" in store.table.schema.names
    assert "slide" in store.table.schema.names
    meta = ChunkMetadata(
        doc_id="doc-1", filename="manual.pptx", doc_type="pptx",
        chunk_index=4, start_char=0, acl_groups=["ALL"],
        chunk_size_tier="medium", content_type="figure",
        figure_id="s3-fig-004", figure_kind="network", body_index=12,
        section_title="Control Plane", caption="Controller topology",
        source_locator="Figure s3-fig-004, slide 3, Control Plane", slide=3,
    )
    store.upsert(["CTRL-01 connects to CTRL-02"], [[0.1, 0.2, 0.3]], [meta])

    chunks = store.get_chunks_by_doc("doc-1", tier="medium")
    assert len(chunks) == 1
    assert chunks[0].metadata.content_type == "figure"
    assert chunks[0].metadata.figure_id == "s3-fig-004"
    assert chunks[0].metadata.slide == 3
    assert chunks[0].metadata.section_title == "Control Plane"
    assert chunks[0].metadata.caption == "Controller topology"


def test_a_passage_keeps_its_first_and_last_page(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    monkeypatch.setattr(settings, "lancedb_table_name", "chunks")
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    lancedb.connect(settings.lancedb_path).create_table("chunks", schema=_old_schema())
    store = VectorStore()

    def add(index, **pages):
        store.upsert([f"passage {index}"], [[0.1, 0.2, 0.3]], [ChunkMetadata(
            doc_id="doc-1", filename="guide.pdf", doc_type="pdf", chunk_index=index, start_char=0,
            acl_groups=["ALL"], chunk_size_tier="large", **pages)])
    add(0, page=4, page_end=5)
    add(1)
    # The version before this one writes rows without the new column.
    row = {k: v for k, v in store.table.search().limit(1).to_list()[0].items() if k != "page_end"}
    store.table.add([{**row, "id": "older", "chunk_index": 2}])
    read = {c.metadata.chunk_index: c.metadata for c in store.get_chunks_by_doc("doc-1", None, "large")}
    assert (read[0].page, read[0].page_end) == (4, 5)
    assert (read[1].page, read[1].page_end) == (None, None)
    assert read[2].page_end is None
