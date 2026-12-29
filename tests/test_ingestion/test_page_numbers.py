"""Every passage from a PDF knows which page or pages it is on."""
import random
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.config import settings
from src.db.metadata import MetadataStore
from src.ingestion.chunker import chunk_text
from src.ingestion.pdf_extract import ExtractedPdf, ProseBlock
from src.retrieval.vector_store import VectorStore
from tests.pdf_maker import make_pdf

TIERS = [(1024, 100), (2048, 200), (4096, 400), (8192, 800)]
PLAN_HEADER = ["Site", "Uplink", "Management address"]


def guide_page(number, lines=45):
    """A page whose every sentence names the page it is on, between a repeated header and footer."""
    return (["Example Network Guide - internal"]
            + [f"Rule {number}-{i} on sheet {number} keeps segment {number * 100 + i} apart from guest traffic."
               for i in range(lines)]
            + ["Do not copy without permission"])


def sheets(text):
    return {int(n) for n in re.findall(r"on sheet (\d+) keeps", text)}


# --- cutting text into passages -------------------------------------------------

@pytest.mark.parametrize("size, overlap", [(60, 10), (200, 20), (1000, 100)])
@pytest.mark.parametrize("joint", ["\n\n", "\n"])
def test_each_passage_covers_exactly_the_pages_its_text_is_from(size, overlap, joint):
    from src.ingestion.page_numbers import passages_with_pages
    r = random.Random(4)
    # Page 1 is all a's, page 2 all b's, and so on, so a passage shows where it is from.
    pages = []
    for number, letter in enumerate("abcdefghij", 1):
        words = [letter * r.randint(1, 9) for _ in range(r.randint(1, 120))]
        text = "".join(w + r.choice([" ", " ", " ", "\n", "\n\n", "\n \n\n"]) for w in words)
        pages.append((r.choice(["", "\n", " "]) + text, number))
    pages[4] = ("  \n", 5)  # an empty page still counts

    passages = passages_with_pages(pages, joint, size, overlap)

    assert [(p.text, p.index) for p in passages] == [
        (c.text, c.index) for c in chunk_text(joint.join(t for t, _ in pages), size, overlap)]
    for p in passages:
        found = sorted(" abcdefghij".index(letter) for letter in set(re.sub(r"\s", "", p.text)))
        assert (p.page, p.page_end) == (found[0], found[-1])


def test_pages_with_the_same_text_are_still_told_apart():
    from src.ingestion.page_numbers import passages_with_pages
    page = "\n\n".join(["Check the link lights, then record the result."] * 12)
    passages = passages_with_pages([(page, n) for n in range(1, 7)], "\n\n", 300, 40)
    assert passages[0].page == 1 and passages[-1].page_end == 6
    for before, after in zip(passages, passages[1:]):
        assert before.page <= after.page <= before.page_end + 1


# --- picture descriptions stand apart from the text ------------------------------

INTRO, STEPS = "The pumps start in the following order:", ["1. The main pump starts.", "2. The spare pump starts.", "3. Both report to the desk."]


def picture(name, page, about):
    return ProseBlock(f"[Figure {name} — illustration]\n{about}\n[/Figure]", page, content_type="figure", figure_id=name)


def read_pdf(*blocks):
    return SimpleNamespace(pdf=ExtractedPdf(prose_blocks=list(blocks)), office=None,
                           parsed=SimpleNamespace(doc_type="pdf", text="", blocks=[]))


@pytest.mark.parametrize("size, overlap", TIERS)
def test_a_picture_does_not_part_a_sentence_from_its_steps(size, overlap):
    from src.ingestion.page_numbers import document_passages
    drawing = "A drawing of two pumps and a desk. " * 70
    prepared = read_pdf(ProseBlock("Overview of the plant.", 0), ProseBlock(INTRO + "\nFigure 4: Start order", 1),
                        picture("p2-fig-001", 1, drawing), ProseBlock("\n".join(STEPS), 1), ProseBlock("The desk is staffed.", 2))
    passages = document_passages(prepared, "text", size, overlap)

    [steps] = [p for p in passages if INTRO in p.text]
    assert STEPS[-1] in steps.text and "A drawing" not in steps.text
    assert [p.index for p in passages] == list(range(len(passages)))
    described = [p for p in passages if "A drawing" in p.text]
    assert described and {(p.page, p.page_end) for p in described} == {(2, 2)}
    assert drawing.count("pumps") <= sum(p.text.count("pumps") for p in described)


def test_the_text_runs_on_around_a_picture():
    from src.ingestion.page_numbers import document_passages
    prepared = read_pdf(ProseBlock("The desk can be reached through", 0), picture("p1-fig-001", 0, "A gate."),
                        ProseBlock("the north gate. " + "It is staffed all day. " * 90, 0))
    assert "reached through\nthe north gate" in document_passages(prepared, "text", 1024, 100)[0].text


def test_a_picture_that_is_on_many_pages_is_described_once():
    from src.ingestion.page_numbers import document_passages
    prepared = read_pdf(*[block for n in range(6) for block in (picture(f"p{n + 1}-fig-001", n, "A skyline."), ProseBlock(f"Chapter {n + 1}", n))],
                        picture("p9-fig-001", 8, "A pump."))
    passages = document_passages(prepared, "text", 1024, 100)
    assert sum(p.text.count("A skyline.") for p in passages) == 1
    assert [p.page for p in passages if "A pump." in p.text] == [9], "also on a page without any text"
    assert all(f"Chapter {n}" in " ".join(p.text for p in passages) for n in range(1, 7))


def test_a_word_document_is_cut_the_same_way():
    from src.ingestion.page_numbers import document_passages
    from src.ingestion.parser import render_document_blocks
    drawing = "A drawing of two pumps and a desk. " * 70
    block = lambda kind, text="", figure=None: SimpleNamespace(block_type=kind, text=text, figure=figure)
    blocks = [block("heading", "Start order"), block("paragraph", INTRO), block("figure", figure=SimpleNamespace(figure_id="f1")),
              *[block("paragraph", s) for s in STEPS]]
    prepared = SimpleNamespace(pdf=None, office=SimpleNamespace(figures=[SimpleNamespace(figure_id="f1", description=drawing)]),
                               parsed=SimpleNamespace(doc_type="docx", text="", blocks=blocks))
    passages = document_passages(prepared, render_document_blocks(blocks, {"f1": drawing}), 1024, 100)
    assert passages[0].text == "\n\n".join(["## Start order", INTRO, *STEPS])
    assert all("A drawing" in p.text or "two pumps" in p.text for p in passages[1:]) and len(passages) > 1


# --- loading a real PDF, both ways ----------------------------------------------

@pytest.fixture
def library(tmp_path, monkeypatch):
    """Real storage and PDF reading, with stand-ins for the models."""
    from src.ingestion.prepared import prepare_document

    async def extract(path, filename="", progress_cb=None, **overrides):
        Library.overrides.append(overrides)
        return await prepare_document(path, filename or path.name)

    def embed(texts, *a, **k):
        return [[0.1, 0.2, 0.3] for _ in texts]
    for name, value in dict(lancedb_path=str(tmp_path / "lance"), lancedb_table_name="chunks", embedding_dimension=3,
                            tabular_duckdb_path=str(tmp_path / "tables.duckdb"), figure_extraction_enabled=False,
                            source_originals_dir=str(tmp_path / "originals"), technical_structure_enabled=False).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("src.ingestion.isolation.extract_in_worker", extract)
    monkeypatch.setattr("src.ingestion.pipeline.extract_in_worker", extract)
    for place in ("embedder", "pipeline", "tabular_ingest"):
        monkeypatch.setattr(f"src.ingestion.{place}.embed_texts", embed)
    monkeypatch.setattr("src.generation.llm_client.generate", lambda **k: "")
    monkeypatch.setattr("src.ingestion.metadata_extractor.extract_metadata", lambda *a, **k: {})
    monkeypatch.setattr("src.api.routes_ingest.get_schema_registry", lambda: type("R", (), {
        "register": lambda self, s: None, "remove": lambda self, *a: None})())
    monkeypatch.setattr("src.api.routes_ingest.get_hint_store", lambda: None)

    async def no_graph(*a, **k):
        return None
    monkeypatch.setattr("src.knowledge.graph_rag.insert_document", no_graph)

    class Library:
        vectors = VectorStore()
        records = MetadataStore(f"sqlite+aiosqlite:///{tmp_path / 'records.db'}")
        overrides = []

        async def load(self, pages, how="queue", name="guide.pdf"):
            await self.records.init()
            path = tmp_path / name
            path.write_bytes(pages.read_bytes() if isinstance(pages, Path) else make_pdf(pages))
            if how == "direct":
                from src.ingestion.pipeline import ingest_document
                return (await ingest_document(path, acl_groups=["engineering"], uploaded_by="t", category="cat",
                                              vector_store=self.vectors, metadata_store=self.records)).doc_id
            from src.ingestion.queue import IngestQueue
            queue = IngestQueue()
            job = queue.get_job(queue.enqueue(
                filename=name, file_path=str(path), acl_groups=["engineering"], uploaded_by="t", category="cat",
                dataset_id=0, auto_categorize=False, build_graph=False))
            await queue._process_job(job, self.vectors, self.records)
            assert not job.error, job.error
            return job.doc_id

        def rows(self, doc_id, tier=None):
            rows = self.vectors.table.search().where(f"doc_id = '{doc_id}'").limit(None).to_list()
            return sorted((r for r in rows if tier in (None, r["chunk_size_tier"])),
                          key=lambda r: (r["chunk_size_tier"], r["chunk_index"]))
    return Library()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["queue", "direct"])
async def test_a_loaded_pdf_has_its_pages(library, how):
    doc_id = await library.load([guide_page(n) for n in range(1, 8)], how)
    tiers = set()
    for row in library.rows(doc_id):
        tiers.add(row["chunk_size_tier"])
        named = sheets(row["text"])
        assert row["page"] <= min(named) and max(named) <= row["page_end"]
        assert row["page_end"] - row["page"] <= max(named) - min(named) + 1
    assert tiers == {"small", "medium", "large", "xlarge"}


@pytest.mark.asyncio
async def test_a_table_row_has_the_page_it_is_printed_on(library):
    def plan(first):
        return [PLAN_HEADER] + [[f"Example-{n}", f"{n}00 Mbps", f"192.0.2.{n}"] for n in range(first, first + 4)]
    doc_id = await library.load([guide_page(1), guide_page(2, 5) + [plan(1)], guide_page(3, 5) + [plan(5)]])
    rows = library.rows(doc_id, "table_row")
    pages = {n: row["page"] for row in rows for n in range(1, 9) if f"192.0.2.{n}" in row["text"]}
    assert pages == {1: 2, 2: 2, 3: 2, 4: 2, 5: 3, 6: 3, 7: 3, 8: 3}


@pytest.mark.asyncio
async def test_a_pdf_with_nothing_but_tables_has_its_pages(library):
    doc_id = await library.load([
        [[PLAN_HEADER] + [[f"Example-{p}{n}", f"{n}00 Mbps", f"198.51.100.{p}{n}"] for n in range(1, 9)]] for p in (1, 2, 3)])
    text = library.rows(doc_id, "small")
    assert text[0]["page"] == 1 and text[-1]["page_end"] == 3


def test_a_table_is_named_after_the_page_a_reader_would_open(tmp_path):
    from src.ingestion.pdf_extract import extract_pdf
    path = tmp_path / "plan.pdf"
    path.write_bytes(make_pdf([guide_page(1), guide_page(2, 5) + [[PLAN_HEADER, ["Example-1", "100 Mbps", "192.0.2.1"]]]]))
    [table] = extract_pdf(path).table_grids
    assert table.sheet_name.startswith("page2_")


# --- adding pages to documents loaded before ------------------------------------

async def load_without_pages(library, pages, name="guide.pdf"):
    """What an earlier version stored. Returns the pages it should have had."""
    doc_id = await library.load(pages, name=name)
    known = {r["id"]: (r["page"], r["page_end"]) for r in library.rows(doc_id)}
    library.vectors.table.update(where=f"doc_id = '{doc_id}'", values_sql={
        "page": "CAST(NULL AS INT)", "page_end": "CAST(NULL AS INT)"})
    return doc_id, known


@pytest.mark.asyncio
async def test_pages_can_be_added_from_the_stored_original(library):
    from src.ingestion.page_numbers import fill_page_numbers
    table = [PLAN_HEADER] + [[f"Example-{n}", f"{n}00 Mbps", f"192.0.2.{n}"] for n in range(1, 5)]
    doc_id, known = await load_without_pages(library, [guide_page(n) for n in range(1, 6)] + [guide_page(6, 5) + [table]])
    before = {r["id"]: r for r in library.rows(doc_id)}

    [report] = await fill_page_numbers(library.records, library.vectors)
    assert report["status"] == "would add pages" and report["passages"] == len(known)
    assert all(r["page"] is None for r in library.rows(doc_id))

    [report] = await fill_page_numbers(library.records, library.vectors, apply=True)
    assert report["status"] == "added pages" and report["without_page"] == 0
    after = {r["id"]: r for r in library.rows(doc_id)}
    assert {i: (r["page"], r["page_end"]) for i, r in after.items()} == known
    unchanged = ("text", "vector", "acl_groups", "chunk_index", "start_char")
    assert all(after[i][k] == before[i][k] for i in before for k in unchanged)

    assert len(library.vectors.search([0.1, 0.2, 0.3], ["engineering"], top_k=500)) == len(before)
    assert library.vectors.search([0.1, 0.2, 0.3], ["someone else"], top_k=500) == []
    # Pictures are what a model reads, so they are skipped.
    assert library.overrides == [{}, *[{"figure_extraction_enabled": False}] * 2]
    assert await fill_page_numbers(library.records, library.vectors, apply=True) == []


@pytest.mark.asyncio
async def test_text_that_is_not_in_the_original_gets_no_page(library):
    from src.ingestion.page_numbers import fill_page_numbers
    doc_id, _ = await load_without_pages(library, [guide_page(1), guide_page(2)])
    odd = library.rows(doc_id, "small")[0]["id"]
    library.vectors.table.update(where=f"id = '{odd}'", values={
        "text": "A picture description that a model wrote, found nowhere in the document itself."})
    [report] = await fill_page_numbers(library.records, library.vectors, apply=True)
    assert report["without_page"] == 1
    assert [r["id"] for r in library.rows(doc_id) if r["page"] is None] == [odd]
    [report] = await fill_page_numbers(library.records, library.vectors)
    assert report["status"] == "no more pages can be told for certain" and report["without_page"] == 1


def test_a_table_row_is_found_by_the_cells_its_sentence_gives():
    from src.ingestion.page_numbers import _row_page
    from src.ingestion.tabular import SheetGrid
    plan = SheetGrid("page2_table1", [["Site", "Address", "Note"], ["Example-1", "192.0.2.1", ""], ["Example-10", "192.0.2.10", "Yes"],
                                      ["Example-2", "192.0.2.2", "Yes"]], [2, 2, 3, 4])
    assert _row_page("Lists the sites. — Site=Example-1", [plan]) == (2, 2)
    assert _row_page("Site=Example-10 (main site), Address=192.0.2.10: Note is Yes", [plan]) == (3, 3)
    assert _row_page("page2_table1 — Site=Example-2, Note=Yes: Address is 192.0.2.2", [plan]) == (4, 4)
    assert _row_page("Site=Example-1, Note=(not specified)", [plan]) == (2, 2)
    assert _row_page("Note=Yes", [plan]) is None  # on two pages
    assert _row_page("Site=Example-2, Owner=Someone else", [plan]) is None  # another table's row
    commands = SheetGrid("page5_table1", [["Command", "Effect"], ["set mtu=1400", "The limit is lower"], ["set mtu=1500", "The limit is lower"]], [5, 5, 6])
    assert _row_page("Lists commands. — Command=set mtu=1500, Effect=The limit is lower", [plan, commands]) == (6, 6)
    assert _row_page("Lists commands. — Command=set mtu=9000, Effect=The limit is lower", [plan, commands]) is None


@pytest.mark.parametrize("size, overlap", TIERS[:3])
def test_a_picture_repeated_on_several_pages_is_placed_by_the_passages_around_it(size, overlap):
    from types import SimpleNamespace
    from src.ingestion.page_numbers import _match, passages_with_pages
    from src.ingestion.pdf_extract import ProseBlock
    prose = ["\n".join(guide_page(n, 30)) for n in range(1, 13)]
    picture = "[Figure]\n" + "\n\n".join(f"Part {i} of the drawing links box {i} to box {i + 1} with a dashed line." for i in range(90)) + "\n[/Figure]"
    shown_on = (3, 6, 7, 11)
    pages = [(text + ("\n\n" + picture if n in shown_on else ""), n) for n, text in enumerate(prose, 1)]
    loaded = passages_with_pages(pages, "\n\n", size, overlap)
    rows = [{"id": str(p.index), "text": p.text, "chunk_size_tier": "small", "chunk_index": p.index} for p in loaded]
    prepared = SimpleNamespace(parsed=SimpleNamespace(blocks=[]), pdf=SimpleNamespace(
        table_grids=[], prose_blocks=[ProseBlock(text, page=n) for n, text in enumerate(prose)]))
    found = _match(rows[::-1], prepared, [(picture, n) for n in shown_on])
    known = {str(p.index): (p.page, p.page_end) for p in loaded}
    assert sum("Part" in r["text"] and "on sheet" not in r["text"] for r in rows) >= 4  # nothing but picture
    for i, (first, last) in found.items():
        assert known[i][0] <= first <= last <= known[i][1]
    # The same picture on two pages in a row can't always be told apart. No page then.
    assert all(known[i][0] in (6, 7) for i in set(known) - set(found))


def test_a_passage_from_text_into_a_picture_on_the_next_page_names_both_pages():
    from types import SimpleNamespace
    from src.ingestion.page_numbers import _match
    from src.ingestion.pdf_extract import ProseBlock
    pages = ["\n".join(guide_page(n, 40)) for n in range(1, 6)]
    picture = "\n".join(f"Box {i} of the drawing is linked to a switch in rack {i}." for i in range(12))
    # The picture stood at the top of page 3, before the text of that page.
    text = pages[1][-400:] + "\n\n[Figure]\n" + picture + "\n[/Figure]\n\n"
    prepared = SimpleNamespace(parsed=SimpleNamespace(blocks=[]), pdf=SimpleNamespace(
        table_grids=[], prose_blocks=[ProseBlock(t, page=n) for n, t in enumerate(pages)]))
    rows = [{"id": "a", "text": text, "chunk_size_tier": "small", "chunk_index": 0},
            {"id": "b", "text": text + pages[2][:300], "chunk_size_tier": "medium", "chunk_index": 0},
            # A phrase in the picture that is printed on a distant page doesn't count.
            {"id": "c", "text": text + "Rule 5-7 on sheet 5 keeps segment 507 apart from guest traffic.", "chunk_size_tier": "large", "chunk_index": 0}]
    assert _match(rows, prepared, [(picture, 3)]) == {"a": (2, 3), "b": (2, 3), "c": (2, 3)}


def test_repeated_text_with_no_passage_to_place_it_by_gets_no_page():
    from types import SimpleNamespace
    from src.ingestion.page_numbers import _match
    picture = "The drawing links box one to box two with a dashed line, and box two to box three."
    prepared = SimpleNamespace(parsed=SimpleNamespace(blocks=[]), pdf=None)
    rows = [{"id": "a", "text": picture, "chunk_size_tier": "small", "chunk_index": 0}]
    assert _match(rows, prepared, [(picture, 3), (picture, 6)]) == {}
    assert _match(rows, prepared, [(picture, 3), (picture, 3)]) == {"a": (3, 3)}


def test_a_picture_description_inside_a_passage_does_not_change_its_pages():
    from src.ingestion.page_numbers import _Pages
    from src.ingestion.pdf_extract import ProseBlock
    pages = ["\n".join(guide_page(n, 20)) for n in range(1, 10)]
    pages[8] += "\nThe hub router in rack four connects to both of the firewalls in rack five."
    lookup = _Pages([ProseBlock(text, page=i) for i, text in enumerate(pages)])
    picture = ("[Figure]\nA drawing with labels that a model described at some length here.\n"
               "The hub router in rack four connects to both of the firewalls in rack five.\n[/Figure]")
    passage = pages[2][-500:] + "\n\n" + picture + "\n\n" + pages[3][:500]
    assert lookup.find(passage) == (3, 4)
    assert lookup.find("Example Network Guide - internal") is None  # on every page
    assert lookup.find("") is None


@pytest.mark.asyncio
async def test_a_document_without_its_original_is_reported_and_left_alone(library, tmp_path):
    import shutil
    from src.ingestion.page_numbers import fill_page_numbers
    doc_id, _ = await load_without_pages(library, [guide_page(1)], "lost.pdf")
    shutil.rmtree(tmp_path / "originals" / doc_id)
    kept, _ = await load_without_pages(library, [guide_page(2)], "kept.pdf")
    reports = {r["filename"]: r for r in await fill_page_numbers(library.records, library.vectors, apply=True)}
    assert reports["lost.pdf"]["status"] == "no stored original"
    assert reports["kept.pdf"]["status"] == "added pages"
    assert all(r["page"] is None for r in library.rows(doc_id))


# --- Visio drawings ---------------------------------------------------------------

def drawing(tmp_path):
    """Page 1 is the background of page 2, so its text is on both."""
    from tests.test_ingestion.test_visio import fixture
    return fixture(tmp_path / "source.vsdx")


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["queue", "direct"])
async def test_a_loaded_drawing_has_its_pages(library, tmp_path, how):
    doc_id = await library.load(drawing(tmp_path), how, "branches.vsdx")
    rows = [r for r in library.rows(doc_id) if r["chunk_size_tier"] != "summary"]
    assert rows and all(r["page"] for r in rows)
    for row in rows:
        pages = range(row["page"], row["page_end"] + 1)
        assert ("Visio page 1:" not in row["text"] or 1 in pages) and ("BRANCH B" not in row["text"] or 2 in pages)
    assert {r["page_end"] for r in rows} >= {2}


@pytest.mark.asyncio
async def test_pages_can_be_added_to_a_loaded_drawing(library, tmp_path):
    from src.ingestion.page_numbers import fill_page_numbers
    doc_id, known = await load_without_pages(library, drawing(tmp_path), "branches.vsdx")
    [report] = await fill_page_numbers(library.records, library.vectors, apply=True)
    assert report["status"] == "added pages"
    pages = {r["id"]: (r["page"], r["page_end"]) for r in library.rows(doc_id)}
    added = {i: p for i, p in pages.items() if p[0]}
    assert added and all(known[i] == p for i, p in added.items())
