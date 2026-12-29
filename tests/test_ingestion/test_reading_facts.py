"""What Sauron keeps about a file after reading it: its pages, what is missing, and what to do about it."""

import pytest

from src.ingestion import pdf_extract, reading
from src.ingestion.figure_extract import FigureRecord, OfficeFigureResult
from src.ingestion.parser import ParsedDocument, parse_document
from src.ingestion.pdf_extract import ExtractedPdf, extract_pdf
from src.ingestion.prepared import PreparedDocument, decode_prepared, encode_prepared, prepare_document
from tests.pdf_maker import make_pdf
from tests.test_ingestion.test_read_again import GUIDE, shelf  # noqa: F401

LINES = ["Every branch router keeps two uplinks to the hub site.", "The second one takes over when the first one is silent."]
DRAWN = "10 w 100 100 m 200 300 300 300 400 100 c S"  # a curve


def pdf(tmp_path, pages, **kwargs):
    path = tmp_path / "guide.pdf"
    path.write_bytes(make_pdf(pages, **kwargs))
    return path


def scans(monkeypatch, found):
    """What text recognition finds on a page, from 0. An exception is raised."""
    def recognize(path, page):
        result = found.get(page, [])
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(pdf_extract, "_partition_scanned", recognize)


def test_each_page_is_reported_before_it_is_read(tmp_path):
    said = []
    extract_pdf(pdf(tmp_path, [LINES] * 3), said.append)
    assert [reading.page_of(message) for message in said] == [(1, 3), (2, 3), (3, 3)]
    assert said[0] == "Reading page 1 of 3" and reading.page_of("Extracting PDF tables") is None


def test_a_page_whose_text_recognition_fails_is_named(tmp_path, monkeypatch):
    scans(monkeypatch, {1: RuntimeError("no model")})
    result = extract_pdf(pdf(tmp_path, [LINES, [], LINES, []]))
    assert (result.pages, result.unread, result.bare) == (4, [1], [])


def test_a_page_with_a_drawing_that_gave_nothing_is_not_a_blank_page(tmp_path, monkeypatch):
    scans(monkeypatch, {})
    assert extract_pdf(pdf(tmp_path, [[], []], before=DRAWN)).bare == [0, 1]
    assert extract_pdf(pdf(tmp_path, [[], []])).bare == []


@pytest.mark.parametrize("found", [{}, {0: RuntimeError("no model")}])
def test_a_few_words_stay_if_text_recognition_finds_none(tmp_path, monkeypatch, found):
    scans(monkeypatch, found)
    assert [b.text for b in extract_pdf(pdf(tmp_path, [["Appendix A"]])).prose_blocks] == ["Appendix A"]


def picture(page, status="complete", **kwargs):
    return FigureRecord(f"p{page + 1}", "A drawing", "diagram", page=page, analysis_status=status, **kwargs)


def prepared(doc_type="pdf", metadata=None, warnings=(), **kwargs):
    return PreparedDocument(ParsedDocument(f"guide.{doc_type}", doc_type, "text", metadata=metadata or {}), warnings=list(warnings), **kwargs)


def test_missing_pages_come_with_advice(tmp_path):
    pages = ExtractedPdf(pages=9, unread=[6], bare=[2, 3], figure_records=[picture(2), picture(3, "unavailable"), picture(6), picture(8)])
    facts = reading.facts(prepared(pdf=pages))
    # Page 3 only shows a picture, which was described. Page 7 has one too, but its text is lost.
    assert facts["missing"] == [4, 7] and facts["pictures"] == [3, 4, 7, 9] and facts["figures"] == 4
    [missing] = [p for p in facts["problems"] if "Pages" in p["why"]]
    assert missing["why"] == "Pages 4 and 7 couldn't be read." and "scan them again" in missing["fix"]
    assert reading.facts(prepared(pdf=ExtractedPdf(pages=9, unread=[6])))["problems"][0]["why"] == "Page 7 couldn't be read."


@pytest.mark.asyncio
async def test_missing_pages_are_in_the_notes_of_the_document(tmp_path, monkeypatch):
    scans(monkeypatch, {1: RuntimeError("no model")})
    monkeypatch.setattr("src.config.settings.figure_extraction_enabled", False)
    result = await prepare_document(pdf(tmp_path, [LINES, []]), "guide.pdf")
    assert "Page 2 couldn't be read." in result.warnings
    assert reading.facts(decode_prepared(encode_prepared(result)))["missing"] == [2]


def make(tmp_path, kind):
    path = tmp_path / f"guide.{kind}"
    if kind == "pdf":
        return pdf(tmp_path, [LINES, LINES])
    if kind == "csv":
        path.write_text("Site,Uplink\nNorth,100\nSouth,200\n")
    elif kind == "txt":
        path.write_text("Two uplinks for every branch.")
    elif kind == "docx":
        import docx
        document = docx.Document()
        document.add_paragraph("Two uplinks for every branch.")
        document.save(path)
    elif kind == "pptx":
        import pptx
        slides = pptx.Presentation()
        for _ in range(3):
            slides.slides.add_slide(slides.slide_layouts[5]).shapes.title.text = "Two uplinks"
        slides.save(path)
    elif kind == "xlsx":
        import openpyxl
        book = openpyxl.Workbook()
        for sheet in (book.active, book.create_sheet("Spare")):
            for row in (["Site", "Uplink"], ["North", 100], ["South", 200], ["East", 300]):
                sheet.append(row)
        book.save(path)
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, unit, pages, tables", [
    ("pdf", "page", 2, 0), ("pptx", "slide", 3, 0), ("xlsx", "sheet", 2, 2), ("csv", "sheet", 1, 1), ("docx", "", 0, 0), ("txt", "", 0, 0)])
async def test_each_type_is_counted_in_its_own_unit(tmp_path, monkeypatch, kind, unit, pages, tables):
    monkeypatch.setattr("src.config.settings.figure_extraction_enabled", False)
    facts = reading.facts(await prepare_document(make(tmp_path, kind), f"guide.{kind}"))
    assert (facts["unit"], facts["pages"], facts["tables"], facts["missing"], facts["problems"]) == (unit, pages, tables, [], [])


def test_visio_pages_and_slides_with_pictures():
    facts = reading.facts(prepared("vsdx", {"visio_pages": [{}, {}, {}]}, office=OfficeFigureResult("", figures=[picture(0), picture(2)])))
    assert (facts["unit"], facts["pages"], facts["pictures"]) == ("page", 3, [1, 3])
    slides = [FigureRecord("a", "A drawing", "diagram", slide=1), FigureRecord("b", "A drawing", "diagram", slide=1)]
    facts = reading.facts(prepared("pptx", {"slides": 4}, office=OfficeFigureResult("", figures=slides)))
    assert (facts["unit"], facts["pages"], facts["pictures"], facts["figures"]) == ("slide", 4, [2], 2)


@pytest.mark.parametrize("warning, words", [
    ("PDF table extraction; using flat text failed: ValueError: broken", "only as plain text"),
    ("Office figure extraction failed: ValueError: broken", "pictures"),
    ("PDF figure extraction failed: ValueError: broken", "pictures"),
    ("Spreadsheet table extraction failed: ValueError: broken", "tables"),
    ("Figure collection limit reached; additional images were omitted.", "more pictures"),
    ("3 pictures are only linked, not stored in the file, and are missing.", "only linked"),
    ("1 picture could not be read and is missing: 1 in WMF format.", "could not be read"),
    ("2 stored figure(s) have no completed visual analysis; available source text and OCR remain searchable.", "2 pictures"),
    ("1 stored figure(s) have no completed visual analysis; available source text and OCR remain searchable.", "1 picture has"),
    ("Visio PNG conversion unavailable: Page count mismatch", "drawings"),
])
def test_a_warning_about_something_missing_becomes_advice(warning, words):
    [problem] = reading.facts(prepared("docx", warnings=[warning]))["problems"]
    assert words in problem["why"] and problem["fix"].endswith(".")
    assert "Error" not in problem["why"] and "failed" not in problem["why"]


def test_a_remark_that_loses_nothing_is_no_problem():
    remarks = ["Visio page 1 (Overview): 2 drop shadow(s) left out; shapes, lines and text are unchanged."]
    assert reading.facts(prepared("vsdx", warnings=remarks))["problems"] == []


@pytest.mark.parametrize("name, error, why, fix", [
    ("Old.vsd", "Document extraction failed: ValueError: Only modern .vsdx Visio documents are supported in this release", "older Visio format", "save it as .vsdx"),
    ("Plan.pdf", "Document extraction failed: ValueError: This PDF is protected with a password.", "password", "without the password"),
    ("Plan.xyz", "Document extraction failed: ValueError: source.xyz: appears to be a binary file, not text", ".xyz files", "PDF, Word"),
    ("Plan.pdf", "Extraction exceeded its memory limit; the API remains available", "memory", "smaller files"),
    ("Plan.pdf", "Extraction exceeded its 900-second time limit", "too long", "smaller files"),
    ("Half.pdf", "Document extraction failed: PDFPageCountError: Unable to get page count.\nSyntax Error: Couldn't read xref table", "damaged", "Open it on your computer"),
    ("Half.docx", "Document extraction failed: PackageNotFoundError: Package not found at '/app/data/extraction/extract-a/source.docx'", "damaged", "save it again"),
    ("Half.xlsx", "Document extraction failed: BadZipFile: File is not a zip file", "damaged", "save it again"),
    ("Text.vsdx", "Document extraction failed: KeyError: \"There is no item named 'visio/document.xml' in the archive\"", "what its name says", "save it again"),
    ("Plan.emf", "Document extraction failed: ValueError: Invalid EMF header (WMF and other formats are not supported)", "damaged", "save it again"),
    ("Plan.pdf", "KeyError: 'x'\nTraceback (most recent call last): /app/src/secret.py", "went wrong", "administrator"),
])
def test_a_failure_is_told_in_plain_words(name, error, why, fix):
    said = reading.explain(RuntimeError(error), name)
    assert why in said["why"] and fix in said["fix"]
    assert not any(word in said["why"] + said["fix"] for word in ("Error", "Traceback", "/app", "failed:"))


def test_a_pdf_with_a_password_is_recognized(tmp_path):
    from pypdf import PdfWriter
    path = tmp_path / "locked.pdf"
    with PdfWriter() as writer:
        writer.append(pdf(tmp_path, [LINES]))
        writer.encrypt("secret-word", algorithm="RC4-128")
        writer.write(path)
    with pytest.raises(ValueError, match="protected with a password"):
        parse_document(path)


@pytest.mark.asyncio
async def test_a_new_file_and_one_read_again_keep_the_same_facts(shelf):  # noqa: F811
    first = await shelf.load()
    size = len(make_pdf(GUIDE, spaces=False))
    assert (first.reading["pages"], first.reading["unit"], first.reading["size"]) == (2, "page", size)
    await shelf.store.update_document(first.doc_id, reading=None)  # as if loaded before this existed
    await shelf.read_again(first)
    assert (await shelf.store.get_document(first.doc_id)).reading == first.reading


@pytest.mark.asyncio
async def test_a_file_loaded_while_the_caller_waits_keeps_them_too(shelf, monkeypatch):  # noqa: F811
    from src.ingestion import isolation, pipeline
    monkeypatch.setattr(pipeline, "extract_in_worker", isolation.extract_in_worker)
    monkeypatch.setattr(pipeline, "embed_texts", lambda texts, *a: [[0.1, 0.2, 0.3] for _ in texts])
    result = await pipeline.ingest_document(
        file_path=pdf(shelf.folder, GUIDE), acl_groups=["ops"], uploaded_by="sam", vector_store=shelf.vectors,
        metadata_store=shelf.store, category="guides", original_filename="guide.pdf", dataset_id=shelf.dataset.id)
    assert (await shelf.store.get_document(result.doc_id)).reading["pages"] == 2


@pytest.mark.asyncio
async def test_an_older_database_does_not_know_them(tmp_path):
    from sqlalchemy import text
    from src.db.metadata import MetadataStore
    address = f"sqlite+aiosqlite:///{tmp_path}/old.db"
    store = MetadataStore(address)
    await store.init()
    await store.add_document("d", "guide.pdf", "pdf", ["ops"], 1, "sam")
    async with store.engine.begin() as connection:
        await connection.execute(text("ALTER TABLE documents DROP COLUMN reading"))
    await store.engine.dispose()
    store = MetadataStore(address)
    await store.init()
    assert (await store.get_document("d")).reading is None
    await store.engine.dispose()
