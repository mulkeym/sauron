"""Reading a file asks the model no more often than needed, and for several things at once."""
import asyncio
import json
import threading
import time
from contextvars import ContextVar
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.config import settings
from src.generation.llm_client import LLMConnectionError, LLMError, LLMTimeoutError
from src.ingestion import figure_extract, prepared_index, tabular_ingest
from src.ingestion.figure_extract import ImageKind, ImageRegion, process_image_regions
from src.ingestion.tabular import SheetGrid
from tests.test_ingestion.test_page_numbers import library  # noqa: F401

PAGES = [["The pump keeps the tank filled.", "Close both valves before you replace it."]]
DRAWING = "\n\nThe drawing shows a pump between two valves. " * 10


# --- the summary ------------------------------------------------------------------

@pytest.fixture
def summary(monkeypatch):
    """Logs every text the model is asked to summarize. ``fails`` has the texts that give nothing."""
    log = SimpleNamespace(texts=[], fails=lambda text: False)

    def answer(text):
        log.texts.append(text)
        return "" if log.fails(text) else f"Summary number {len(log.texts)}"
    monkeypatch.setattr("src.ingestion.metadata_extractor.extract_metadata", lambda text, name: {"summary": answer(text)})
    monkeypatch.setattr("src.generation.llm_client.generate", lambda **k: answer(k["user_prompt"]))
    return log


def with_pictures(monkeypatch):
    real = prepared_index.index_prepared

    async def index(*a, **k):
        sheets, prose, figures = await real(*a, **k)
        return sheets, prose + DRAWING, figures
    for place in ("prepared_index", "pipeline"):
        monkeypatch.setattr(f"src.ingestion.{place}.index_prepared", index)


async def summary_of(library, how):  # noqa: F811
    doc_id = await library.load(PAGES, how)
    [doc] = await library.records.list_documents()
    texts = [r["text"] for r in library.vectors.table.search().limit(None).to_list() if r["chunk_size_tier"] == "medium"]
    assert doc.doc_id == doc_id and texts
    return texts


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["queue", "direct"])
async def test_the_summary_is_written_once_with_the_pictures(library, summary, monkeypatch, how):  # noqa: F811
    with_pictures(monkeypatch)
    texts = await summary_of(library, how)
    assert len(summary.texts) == 1 and "between two valves" in summary.texts[0] and "keeps the tank" in summary.texts[0]
    assert all("Summary number 1" in text for text in texts)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["queue", "direct"])
async def test_a_document_without_pictures_is_summarized_once_too(library, summary, how):  # noqa: F811
    texts = await summary_of(library, how)
    assert len(summary.texts) == 1 and "keeps the tank" in summary.texts[0]
    assert all("Summary number 1" in text for text in texts)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["queue", "direct"])
async def test_if_the_longer_text_gives_no_summary_the_text_alone_does(library, summary, monkeypatch, how):  # noqa: F811
    with_pictures(monkeypatch)
    summary.fails = lambda text: "between two valves" in text
    texts = await summary_of(library, how)
    assert len(summary.texts) == 2 and "between two valves" not in summary.texts[1]
    assert all("Summary number 2" in text for text in texts)


def test_the_summary_starts_with_room_for_a_model_that_thinks(monkeypatch):
    from src.ingestion import metadata_extractor
    asked = {}
    monkeypatch.setattr(metadata_extractor, "generate", lambda **k: asked.update(k) or '{"summary": "Short."}')
    assert metadata_extractor.extract_metadata("Text", "guide.pdf")["summary"] == "Short."
    assert asked["full_first"] is True


# --- pictures ---------------------------------------------------------------------

SESSION = ContextVar("session", default=None)


def pictures(*numbers):
    return [ImageRegion(page=place, index=0, image_bytes=f"picture {n}".encode(), width=800, height=600, source="embedded",
                        content_hash=f"hash-{n}", figure_id=f"fig-{place}") for place, n in enumerate(numbers)]


@pytest.fixture
def model(monkeypatch):
    """A vision model that takes a moment. ``error(n, others)`` may raise for a picture."""
    m = SimpleNamespace(asked=[], now=0, most=0, reading=0, most_reading=0, error=lambda n, others: None, wait=0.05, sessions=set())
    lock = threading.Lock()

    def describe(*a, image_bytes, **k):
        n = int(image_bytes.decode().split()[1])
        with lock:
            m.asked.append(n)
            m.now += 1
            m.most = max(m.most, m.now)
            m.sessions.add(SESSION.get())
        try:
            time.sleep(m.wait / (n + 1))  # the later ones are done first
            if error := m.error(n, m.now - 1):
                raise error
            return f"[Figure p.1 — network]\nNodes:\n- DEVICE-{n}\n[/Figure]"
        finally:
            with lock:
                m.now -= 1

    def read(image):
        with lock:
            m.reading += 1
            m.most_reading = max(m.most_reading, m.reading)
        time.sleep(0.005)
        with lock:
            m.reading -= 1
        return f"Label of {image.decode()}"
    monkeypatch.setattr("src.generation.llm_client.generate_vision", describe)
    monkeypatch.setattr(figure_extract, "ocr_image", read)
    monkeypatch.setattr(figure_extract, "classify_region", lambda region: ImageKind.NETWORK)
    for name, value in dict(llm_concurrency=3, figure_ocr_first=True, figure_max_per_doc=20, figure_store_max_per_doc=100).items():
        monkeypatch.setattr(settings, name, value)
    return m


def test_pictures_are_described_side_by_side_and_stay_in_order(model):
    result = process_image_regions(pictures(0, 1, 2, 3, 4, 5, 6))
    assert model.most == 3, "as many calls at once as the settings allow"
    assert model.most_reading == 1, "reading the letters needs memory"
    assert sorted(model.asked) == list(range(7)), "each once"
    assert [(r.figure_id, f"DEVICE-{n}" in r.description) for n, r in enumerate(result.figure_records)] == [(f"fig-{n}", True) for n in range(7)]
    assert [b.page for b in result.prose_blocks] == [0, 1, 2, 3, 4, 5, 6]


def test_one_at_a_time_gives_the_same_result(model, monkeypatch):
    side_by_side = process_image_regions(pictures(0, 1, 0, 2, 1, 3))
    model.asked.clear()
    model.most = 0
    monkeypatch.setattr(settings, "llm_concurrency", 1)
    assert process_image_regions(pictures(0, 1, 0, 2, 1, 3)) == side_by_side
    assert model.most == 1 and sorted(model.asked) == [0, 1, 2, 3], "a repeated picture is described once"


@pytest.mark.parametrize("error", [LLMTimeoutError("timed out after 90s"), LLMConnectionError("503 busy")])
def test_a_picture_that_had_to_wait_too_long_beside_others_is_asked_again_alone(model, error):
    """Otherwise a slow model server would leave it with only the letters read from it."""
    model.error = lambda n, others: error if others else None
    result = process_image_regions(pictures(0, 1, 2, 3))
    assert all(f"DEVICE-{n}" in r.description for n, r in enumerate(result.figure_records)) and len(result.figure_records) == 4


def test_a_picture_that_fails_alone_too_keeps_what_was_read_from_it(model):
    model.error = lambda n, others: LLMTimeoutError("timed out after 90s") if n == 1 else None
    result = process_image_regions(pictures(0, 1, 2))
    assert ["DEVICE" in r.description for r in result.figure_records] == [True, False, True]
    assert "Label of picture 1" in result.figure_records[1].description
    assert model.asked.count(1) == 3, "beside others, then alone with both questions, as before"


def test_other_errors_are_not_asked_again(model):
    model.error = lambda n, others: LLMError("no picture support") if n == 1 else None
    process_image_regions(pictures(0, 1, 2))
    assert model.asked.count(1) == 2, "both questions, as before"


def test_no_more_pictures_are_described_than_allowed(model, monkeypatch):
    monkeypatch.setattr(settings, "figure_max_per_doc", 2)
    result = process_image_regions(pictures(0, 0, 1, 2, 3))
    assert sorted(model.asked) == [0, 1] and result.figures_skipped == 2


def test_calls_keep_the_session_they_belong_to(model):
    token = SESSION.set("upload-7")
    try:
        process_image_regions(pictures(0, 1, 2))
    finally:
        SESSION.reset(token)
    assert model.sessions == {"upload-7"}


def test_a_repeated_picture_of_a_table_gives_one_table(monkeypatch, model):
    def read_table(region):
        return [table(9)], [figure_extract.ProseBlock(text="A table of sites", page=region.page)]
    monkeypatch.setattr(figure_extract, "run_strategy", read_table)
    result = process_image_regions(pictures(0, 1, 0))
    assert len(result.table_grids) == 2 and len(result.figure_records) == 3


def test_a_repeated_picture_keeps_its_kind_and_letters_everywhere(monkeypatch, model):
    monkeypatch.setattr("src.figures.storage.save_region", lambda region: {"full": {"key": region.content_hash}})
    result = process_image_regions(pictures(0, 1, 0))
    assert [r.kind for r in result.figure_records] == ["network"] * 3
    monkeypatch.setattr(figure_extract, "run_strategy", lambda region: ([], []))
    result = process_image_regions(pictures(0, 1, 0))
    assert [r.description for r in result.figure_records] == [f"Label of picture {n}" for n in (0, 1, 0)]


def test_a_picture_that_gave_nothing_is_tried_again_where_it_occurs_next(monkeypatch, model):
    tried = []

    def fails_first(region):
        tried.append(region.page)
        if len(tried) == 1:
            raise ValueError("could not be read")
        return [], [figure_extract.ProseBlock(text="Two switches", page=region.page)]
    monkeypatch.setattr(figure_extract, "run_strategy", fails_first)
    result = process_image_regions(pictures(0, 0, 0))
    assert tried == [0, 1] and result.figures_skipped == 1 and result.figures_used == 2


def test_a_page_whose_table_is_text_already_is_left_out_wherever_it_occurs(monkeypatch, model):
    monkeypatch.setattr(figure_extract, "classify_region", lambda region: ImageKind.TABLE)
    asked = []
    monkeypatch.setattr(figure_extract, "run_strategy", lambda region: asked.append(region.page) or (
        [table(region.page)], [figure_extract.ProseBlock(text="A table of sites", page=region.page)]))
    regions = [replace(r, source="page_render") for r in pictures(0, 0, 0)]
    result = process_image_regions(regions, digital_table_pages={0, 2})
    assert [g.sheet_name for g in result.table_grids] == ["page1_table1"], "only page 1 has no table as text"
    assert result.figures_used == 1 and result.figures_skipped == 2 and asked == [1]


def test_running_out_of_memory_stops_the_rest():
    """It is no fault of one picture, and the others would only make it worse."""
    from src.ingestion.side_by_side import side_by_side
    begun = []

    def work(n):
        begun.append(n)
        time.sleep(0.02)
        if n == 0:
            raise MemoryError
        time.sleep(0.05)
    with pytest.raises(MemoryError):
        side_by_side(work, range(30))
    assert len(begun) < 15


def test_progress_is_reported_from_the_thread_that_waits(model):
    seen = []
    process_image_regions(pictures(0, 1, 0, 2), progress_cb=lambda text: seen.append((text, threading.current_thread())))
    assert [text for text, _ in seen] == [f"Extracting figures ({n}/3)…" for n in range(4)]
    assert {thread for _, thread in seen} == {threading.current_thread()}


def test_a_drawing_asked_again_alone_is_described_once(monkeypatch):
    """The first try must leave nothing behind in the record."""
    from src.ingestion.emf import analyze_diagram
    from src.ingestion.figure_extract import FigureRecord
    from src.ingestion.side_by_side import side_by_side
    from tests.test_ingestion.test_emf import png_bytes
    lock, now, asked = threading.Lock(), [0], []

    def describe(**k):
        with lock:
            now[0] += 1
            asked.append(now[0])
        try:
            time.sleep(0.05)
            if now[0] > 1:
                raise LLMTimeoutError("timed out after 90s")
            return "Two switches"
        finally:
            with lock:
                now[0] -= 1

    def no_letters(*a, **k):
        raise RuntimeError("cannot read")
    monkeypatch.setattr("src.generation.llm_client.generate_vision", describe)
    monkeypatch.setattr("pytesseract.image_to_string", no_letters)
    records = [FigureRecord(f"d{n}", f"Page {n}", "diagram") for n in range(3)]
    side_by_side(lambda record: analyze_diagram(record, png_bytes()), records)
    assert max(asked) > 1, "they did run side by side"
    for n, record in enumerate(records):
        assert record.source_text == f"Page {n}" and record.vision_description == "Two switches"
        assert record.description.count("Two switches") == 1 and record.description.startswith(f"Page {n}")
        assert len(record.render_warnings) == 1


# --- tables -----------------------------------------------------------------------

def table(n, rows=3):
    return SheetGrid(f"page{n}_table1", [["Site", "Speed"]] + [[f"Example-{n}-{r}", str(100 * r + n)] for r in range(1, rows + 1)],
                     row_pages=[n] * (rows + 1))


@pytest.fixture
def shop(tmp_path, monkeypatch):
    s = SimpleNamespace(now=0, most=0, during=lambda: None, stored=[], schemas=[], saved=[], error=lambda name, others: None)
    lock = threading.Lock()

    def describe(**k):
        with lock:
            s.now += 1
            s.most = max(s.most, s.now)
        try:
            time.sleep(0.05)
            s.during()
            name = k["user_prompt"].split("\n")[0].removeprefix("Sheet: ")
            if error := s.error(name, s.now - 1):
                raise error
            return json.dumps({"key_columns": ["site"], "measure_columns": ["speed"], "table_description": f"About {name}",
                               "column_descriptions": {"site": "Place", "speed": "Mbps"}})
        finally:
            with lock:
                s.now -= 1

    async def save(schema):
        s.saved.append(schema.table)
    monkeypatch.setattr(settings, "tabular_duckdb_path", str(tmp_path / "tables.duckdb"))
    monkeypatch.setattr(settings, "llm_concurrency", 3)
    monkeypatch.setattr(tabular_ingest, "embed_texts", lambda texts: [[0.1, 0.2, 0.3] for _ in texts])
    monkeypatch.setattr("src.api.routes_ingest.get_hint_store", lambda: None)

    async def ingest(grids, **options):
        return await tabular_ingest.ingest_grids(
            grids, "doc", "guide.pdf", "pdf", ["ALL"], "",
            SimpleNamespace(upsert=lambda texts, vectors, metadatas: s.stored.extend(zip(texts, metadatas))),
            SimpleNamespace(save_schema=save), schema_registry=SimpleNamespace(register=s.schemas.append), generate_fn=describe, **options)
    s.ingest = ingest
    return s


@pytest.mark.asyncio
async def test_tables_are_described_side_by_side_and_stay_in_order(shop):
    _, stored = await shop.ingest([table(n) for n in range(1, 8)])
    assert shop.most == 3 and stored == {f"page{n}_table1" for n in range(1, 8)}
    assert [m.chunk_index for _, m in shop.stored] == list(range(21))
    assert [m.page for _, m in shop.stored] == [n for n in range(1, 8) for _ in range(3)]
    assert all(f"About page{m.page}_table1" in text for text, m in shop.stored)
    assert [s.description for s in shop.schemas] == [f"About page{n}_table1" for n in range(1, 8)]
    assert len(shop.saved) == 7


@pytest.mark.asyncio
async def test_others_can_use_sauron_while_a_table_is_described_and_embedded(shop, monkeypatch):
    loop, served = asyncio.get_running_loop(), []

    async def someone_else(during):
        served.append(during)

    def wait_for_someone_else(during):
        """Nobody can be served while the server itself does this work."""
        asyncio.run_coroutine_threadsafe(someone_else(during), loop).result(timeout=2)
    shop.during = lambda: wait_for_someone_else("describing")
    monkeypatch.setattr(tabular_ingest, "embed_texts",
                        lambda texts: wait_for_someone_else("embedding") or [[0.1, 0.2, 0.3] for _ in texts])
    _, stored = await shop.ingest([table(1)])
    assert served == ["describing", "embedding"] and len(stored) == 1
    assert shop.schemas[0].description == "About page1_table1"


@pytest.mark.asyncio
async def test_questions_can_read_the_tables_while_others_are_described(shop):
    from src.ingestion.tabular_store import connect_tabular
    seen = []

    def question():
        with connect_tabular(read_only=True) as con:
            seen.append(con.execute("SELECT count(*) FROM information_schema.tables").fetchone()[0])
    shop.during = question
    _, stored = await shop.ingest([table(n) for n in range(1, 5)])
    assert len(stored) == 4 and seen == [4] * 4


@pytest.mark.asyncio
async def test_a_table_the_model_cannot_describe_is_stored_all_the_same(shop):
    shop.error = lambda name, others: LLMError("no answer") if name == "page2_table1" else None
    _, stored = await shop.ingest([table(n) for n in range(1, 4)])
    assert len(stored) == 3 and len(shop.stored) == 9
    assert [s.description.startswith("About") for s in shop.schemas] == [True, False, True]


@pytest.mark.asyncio
async def test_a_table_that_had_to_wait_too_long_beside_others_is_described_alone(shop):
    shop.error = lambda name, others: LLMTimeoutError("timed out after 300s") if others else None
    await shop.ingest([table(n) for n in range(1, 5)])
    assert [s.description for s in shop.schemas] == [f"About page{n}_table1" for n in range(1, 5)]


@pytest.mark.asyncio
async def test_tables_without_a_clear_layout_keep_their_place_between_the_others(shop, monkeypatch):
    messy = table(2)
    real = tabular_ingest.classify_sheet
    monkeypatch.setattr(tabular_ingest, "classify_sheet", lambda g: replace(real(g), route="messy") if g is messy else real(g))
    monkeypatch.setattr(tabular_ingest, "find_table_region", lambda rows: (0, len(rows)))
    monkeypatch.setattr(tabular_ingest, "messy_region_narratives", lambda grid, region: [f"Row {r}" for r in range(1, 4)])
    _, stored = await shop.ingest([table(1), messy, table(3)])
    assert stored == {"page1_table1", "page3_table1"}
    assert [(m.page, m.chunk_index) for _, m in shop.stored] == [(1, 0), (1, 1), (1, 2), (2, 3), (2, 4), (2, 5), (3, 6), (3, 7), (3, 8)]


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
async def test_a_table_that_cannot_be_stored_stops_only_a_strict_reading(shop, monkeypatch, strict):
    real = tabular_ingest.load_sheet_to_duckdb

    def load(con, doc_id, name, *rest):
        if name == "page2_table1":
            raise ValueError("broken table")
        return real(con, doc_id, name, *rest)
    monkeypatch.setattr(tabular_ingest, "load_sheet_to_duckdb", load)
    grids = [table(n) for n in range(1, 4)]
    if strict:
        with pytest.raises(ValueError):
            await shop.ingest(grids, strict=True)
    else:
        _, stored = await shop.ingest(grids)
        assert stored == {"page1_table1", "page3_table1"} and [m.page for _, m in shop.stored] == [1, 1, 1, 3, 3, 3]
