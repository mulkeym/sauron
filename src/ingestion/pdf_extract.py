"""Extract prose + tables from PDFs.

Digital pages -> pdfplumber (precise cell grids + text). Scanned pages ->
unstructured hi_res + tesseract OCR. Tables are normalized to the existing
``SheetGrid`` so the Excel tabular pipeline ingests them unchanged. Fail-open:
the caller falls back to flat-text parsing if extraction raises.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import SpooledTemporaryFile

from src.ingestion.tabular import SheetGrid, classify_sheet

logger = logging.getLogger(__name__)


@dataclass
class ProseBlock:
    text: str
    page: int
    bbox: tuple[float, float, float, float] | None = None
    font_size: float | None = None
    content_type: str = "text"
    figure_id: str = ""


@dataclass
class ExtractedPdf:
    prose_blocks: list[ProseBlock] = field(default_factory=list)
    table_grids: list[SheetGrid] = field(default_factory=list)
    method: str = "digital"          # "digital" | "ocr" | "mixed"
    # Positioned digital text lines used to place figures between surrounding
    # prose. The public prose stream remains page-sized until enrichment.
    layout_blocks: list[ProseBlock] = field(default_factory=list)
    figure_records: list = field(default_factory=list)
    pages: int = 0
    unread: list[int] = field(default_factory=list)  # their text recognition failed
    bare: list[int] = field(default_factory=list)    # something is drawn there, but no text was found


@dataclass
class _Table:
    """A table on one page, and its text for when it isn't stored as a table."""
    grid: SheetGrid
    text: ProseBlock
    whole: bool  # its cells have everything that is written inside its outline
    columns: list[float] = field(default_factory=list)  # their edges, from the left side of the table, if they are drawn
    fonts: list[set] = field(default_factory=list)      # of each row that has text
    starts_page: bool = False  # nothing but running titles stands above it
    ends_page: bool = False    # nothing but page numbers and the like stands below it


def table_text(grid: SheetGrid) -> str:
    """A table as lines of text, row by row, so that a value stays beside its name."""
    return "\n".join(" | ".join(cell for cell in row if cell) for row in grid.rows)


def _table(grid: SheetGrid, page: int, written: str, bbox=None, guessed: bool = False) -> _Table:
    """``written`` is the plain text at that place. It is the better text if cells are
    missing something, or if columns that were only ``guessed`` may cut through words."""
    whole = sum(len("".join(cell.split())) for row in grid.rows for cell in row) >= len("".join(written.split()))
    text = written if written and (guessed or not whole) else table_text(grid)
    return _Table(grid, ProseBlock(text, page, bbox), whole)


def normalize_grid(raw_rows: list[list], sheet_name: str, page: int | None = None) -> SheetGrid:
    """Coerce a raw extracted table into a SheetGrid: None -> "", drop
    fully-empty rows and fully-empty columns. ``page`` is the PDF page, from 1."""
    rows = [["" if c is None else str(c).strip() for c in row] for row in raw_rows]
    rows = [r for r in rows if any(c != "" for c in r)]
    if not rows:
        return SheetGrid(sheet_name=sheet_name, rows=[])
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]   # pad ragged rows
    keep = [i for i in range(width) if any(r[i] != "" for r in rows)]
    rows = [[r[i] for i in keep] for r in rows]
    return SheetGrid(sheet_name=sheet_name, rows=rows, row_pages=[page] * len(rows) if page else [])


def _same_titles(row: list[str], other: list[str]) -> bool:
    return ["".join(cell.split()) for cell in row] == ["".join(cell.split()) for cell in other]


def _goes_on(first: _Table, part: _Table) -> bool:
    """Whether ``part``, at the top of the next page, has more rows of the table that starts
    with ``first``, though without its column titles. Only if there are signs for it: the
    same columns, and a first row that isn't set like the titles, but like the other rows."""
    if not (first.fonts and part.fonts and len(first.columns) == len(part.columns)
            and len(first.grid.rows[0]) == len(part.grid.rows[0])):
        return False
    titles, others = first.fonts[0], set().union(*first.fonts[1:])
    return (all(abs(a - b) <= 2 for a, b in zip(first.columns, part.columns))
            and bool(part.fonts[0] & (others - titles)))


def _stitch(tables: list[_Table]) -> list[tuple[SheetGrid, list[int]]]:
    """The tables, each with the positions of its parts in ``tables``.

    A table goes on if it is the last thing on its page and the first thing on the next one.
    The same column titles alone don't tell: many tables of a document can share them."""
    out: list[tuple[SheetGrid, list[int]]] = []
    ended: dict[int, int] = {}  # page -> the table that it ends with, by its position in ``out``
    for n, part in enumerate(tables):
        rows, pages, page = part.grid.rows, part.grid.row_pages, part.text.page
        at = ended.get(page - 1) if part.starts_page else None
        titled = at is not None and _same_titles(out[at][0].rows[0], rows[0])
        if at is not None and (titled or _goes_on(tables[out[at][1][0]], part)):
            table, parts = out[at]
            table.rows.extend(rows[titled:])      # without the repeated titles
            table.row_pages.extend(pages[titled:])
            parts.append(n)
        else:
            at = len(out)
            out.append((SheetGrid(sheet_name=part.grid.sheet_name, rows=[list(r) for r in rows], row_pages=list(pages)), [n]))
        if part.ends_page:
            ended[page] = at
    return out


def grid_width_consistent(grid: SheetGrid) -> bool:
    """True if every data row has the same cell count as the header row. A
    mismatch signals a sheared/misaligned extraction; such a grid should be
    demoted to messy-region narratives rather than loaded as a DuckDB table."""
    if len(grid.rows) < 2:
        return True
    header_w = len(grid.rows[0])
    return all(len(r) == header_w for r in grid.rows[1:])


DIGITAL_MIN_CHARS = 20   # a page with fewer extractable chars is treated as scanned
_MARGIN = 0.08           # of the page height, at the top and the bottom: room for running titles and page numbers
_CLEAR_GAP = 24          # points: a running title stands apart, a line that introduces a table is closer

# Spike confirmed default lattice works for ruled grids; text strategy is the
# fallback for borderless tables.
_TABLE_SETTINGS = {"vertical_strategy": "text", "horizontal_strategy": "text"}


# How far apart letters are, as a share of the font size, when a new word starts.
_WORD_GAP = {"x_tolerance_ratio": 0.15}


def _word_gap(page) -> dict:
    """How to tell words apart on this page; empty for pdfplumber's own setting.

    Some programs save no space characters and only move the words apart. In small print
    those gaps are narrower than pdfplumber's fixed three points, which glues whole
    sentences together. Pages with spaces keep the fixed gap: the narrower one could cut
    a widely spaced heading into letters.
    """
    chars = page.chars
    spaces = sum(char["text"].isspace() for char in chars)
    return _WORD_GAP if spaces * 50 < len(chars) else {}


def _text_table_splits_words(page, table) -> bool:
    """Reject inferred columns cutting through prose words, retaining prose.

    This applies only to borderless/text-strategy candidates. Ruled tables and
    ambiguous candidates keep the existing extraction path.
    """
    try:
        cells = [cell for cell in table.cells if cell is not None]
        cuts = sorted({float(cell[i]) for cell in cells for i in (0, 2)})
        x0, top, x1, bottom = table.bbox
        words = [word for word in page.extract_words(**_word_gap(page))
                 if x0 <= (word['x0'] + word['x1']) / 2 <= x1
                 and top <= (word['top'] + word['bottom']) / 2 <= bottom]
        split = sum(any(word['x0'] + 0.5 < cut < word['x1'] - 0.5 for cut in cuts)
                    for word in words)
        return split >= 2 and split / max(1, len(words)) >= 0.10
    except MemoryError:
        raise
    except (AttributeError, TypeError, KeyError, ValueError):
        return False


def _edges(table) -> list[float]:
    """Where the columns of a table start and end, from its left side."""
    return [edge - table.bbox[0] for edge in sorted({round(cell[side], 1) for cell in table.cells for side in (0, 2)})]


def _row_fonts(page, table) -> list[set]:
    """The fonts and sizes of each row that has text."""
    letters = [(c, (c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2) for c in page.chars if not c["text"].isspace()]
    rows = [{(c["fontname"], round(c["size"], 1)) for c, x, y in letters if left <= x <= right and top <= y <= bottom}
            for left, top, right, bottom in (row.bbox for row in table.rows)]
    return [fonts for fonts in rows if fonts]


def _page_tables(page, page_no: int) -> tuple[list[SheetGrid], list, bool]:
    """Extract tables once and keep where they are for prose/figure placement. Also tells
    whether the tables have no rules, so that their columns are only guessed."""
    grids: list[SheetGrid] = []
    found: list = []
    gap = _word_gap(page)
    tables = page.find_tables() or []
    inferred = not tables
    if inferred:
        tables = page.find_tables(table_settings={
            **_TABLE_SETTINGS, **{f"text_{name}": value for name, value in gap.items()}}) or []
    for n, table in enumerate(tables):
        if inferred and _text_table_splits_words(page, table):
            logger.info("PDF page %s: inferred table columns split words; retaining original prose", page_no)
            continue
        if _in_margin(table.bbox, page.height):
            continue  # a page number in a box, for example, which stays in the text
        raw = table.extract(**gap)
        # The model sees this name, so it counts pages from 1 like a PDF viewer.
        g = normalize_grid(raw, sheet_name=f"page{page_no + 1}_table{n + 1}", page=page_no + 1)
        if g.rows:
            # Check integrity on the RAW table (before normalize pads it), so a
            # sheared/mis-aligned extraction is visible rather than silently
            # rectangularized. Fail-open: still ingest; classify_sheet routes it.
            if not grid_width_consistent(SheetGrid(sheet_name=g.sheet_name, rows=raw)):
                logger.warning(
                    "PDF table %s has inconsistent row widths (possible "
                    "mis-extraction); ingesting anyway", g.sheet_name)
            grids.append(g)
            found.append(table)
    return grids, found, inferred


def _in_margin(bbox: tuple, height: float) -> bool:
    return bbox[3] < height * _MARGIN or bbox[1] > height * (1 - _MARGIN)


def _repeated(pages: dict[int, list[ProseBlock]]) -> set[int]:
    """The blocks, by id, that stand at the same height on a page close by with the same
    words, numbers aside: running titles, boxes with the document's name, page numbers."""
    def words(block):
        return re.sub(r"\d+", "", block.text)
    places: dict[tuple, list[float]] = {}
    for page, blocks in pages.items():
        for block in blocks:
            places.setdefault((page, words(block)), []).append(block.bbox[1])
    return {id(block) for page, blocks in pages.items() for block in blocks
            if any(abs(top - block.bbox[1]) <= 3 for near in (-2, -1, 1, 2) for top in places.get((page + near, words(block)), []))}


def _place(table: _Table, blocks: list[ProseBlock], height: float, repeated: set[int]) -> None:
    """Note whether the table is the first and the last thing on its page."""
    _, top, _, bottom = table.text.bbox

    def running(block, gap):
        return id(block) in repeated or (_in_margin(block.bbox, height) and gap > _CLEAR_GAP)
    others = [block for block in blocks if block is not table.text]
    table.starts_page = all(running(b, top - b.bbox[3]) for b in others if b.bbox[1] < top)
    table.ends_page = all(running(b, b.bbox[1] - bottom) for b in others if b.bbox[1] >= top)


def _layout_line_text(line: dict) -> str:
    """Recover word gaps hidden by sheared glyph bounds in synthetic italics.

    PDF glyph boxes include the italic overhang; their overlap is not the pen
    advance. Use the text matrix's baseline origin and advance for horizontal,
    sheared lines only. Never guess word boundaries from capitalization.
    """
    import math
    from pdfplumber.utils import extract_text

    original = (line.get("text") or "").strip()
    chars = line.get("chars") or []
    if not chars or not any(abs((c.get("matrix") or (0, 0, 0))[2]) > 1e-6 for c in chars):
        return original
    adjusted = []
    for char in chars:
        matrix = char.get("matrix")
        advance = char.get("adv")
        if (not matrix or len(matrix) != 6 or advance is None
                or not all(math.isfinite(v) for v in (*matrix, advance))
                or not char.get("upright") or abs(matrix[1]) > 1e-6
                or matrix[0] <= 0 or matrix[3] <= 0 or advance < 0):
            return original
        x0 = matrix[4]
        x1 = x0 + matrix[0] * advance
        adjusted.append({**char, "x0": x0, "x1": x1, "width": x1 - x0})
    restored = (extract_text(adjusted, **_WORD_GAP) or "").strip()
    # The repair may insert whitespace, but must preserve all source characters.
    if "".join(restored.split()) != "".join(original.split()):
        return original
    return restored


def _in_table(line: ProseBlock, bbox: tuple) -> bool:
    x0, top, x1, bottom = line.bbox
    return bbox[0] <= (x0 + x1) / 2 <= bbox[2] and bbox[1] <= (top + bottom) / 2 <= bbox[3]


def _reading_order(block: ProseBlock) -> tuple:
    return (block.bbox[1], block.bbox[0]) if block.bbox else (0, 0)


def _page_layout_lines(page, page_no: int) -> list[ProseBlock]:
    """Positioned text lines, those of tables too, in page reading order."""
    lines: list[ProseBlock] = []
    try:
        raw_lines = page.extract_text_lines(return_chars=True, **_word_gap(page)) or []
    except MemoryError:
        raise
    except Exception:
        raw_lines = []
    for line in raw_lines:
        text = _layout_line_text(line)
        if not text:
            continue
        x0 = float(line.get("x0", 0) or 0)
        top = float(line.get("top", 0) or 0)
        x1 = float(line.get("x1", x0) or x0)
        bottom = float(line.get("bottom", top) or top)
        chars = line.get("chars") or []
        sizes = [float(c.get("size", 0) or 0) for c in chars if c.get("size")]
        font_size = max(sizes) if sizes else None
        lines.append(ProseBlock(
            text=text, page=page_no, bbox=(x0, top, x1, bottom),
            font_size=font_size,
        ))
    return sorted(lines, key=_reading_order)


def _page_prose(page, table_bboxes: list[tuple]) -> str:
    """Fallback text using the table bounds already detected on this page."""
    gap = _word_gap(page)
    if not table_bboxes:
        return page.extract_text(**gap) or ""

    def outside_tables(obj):
        x0, top = obj.get("x0", 0), obj.get("top", 0)
        return not any(
            bx0 <= x0 <= bx1 and btop <= top <= bbot
            for (bx0, btop, bx1, bbot) in table_bboxes
        )

    filtered = page.filter(outside_tables)
    try:
        return filtered.extract_text(**gap) or ""
    finally:
        filtered.close()


def _html_to_grid(html: str, sheet_name: str, page: int | None = None) -> SheetGrid | None:
    """Parse an unstructured Table element's text_as_html into a SheetGrid."""
    from html.parser import HTMLParser

    class _T(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self._row, self._cell, self._in = [], [], [], False
        def handle_starttag(self, tag, attrs):
            if tag == "tr": self._row = []
            elif tag in ("td", "th"): self._in, self._cell = True, []
        def handle_endtag(self, tag):
            if tag in ("td", "th"):
                self._row.append("".join(self._cell).strip()); self._in = False
            elif tag == "tr":
                self.rows.append(self._row)
        def handle_data(self, data):
            if self._in: self._cell.append(data)

    p = _T(); p.feed(html or "")
    g = normalize_grid(p.rows, sheet_name, page)
    return g if g.rows else None


def _partition_scanned(path: Path, page_no: int):
    """OCR a one-page PDF; Unstructured does not support page_numbers."""
    from pypdf import PdfReader, PdfWriter
    from unstructured.partition.pdf import partition_pdf

    # Spill large pages to an anonymous temporary file. Closing it (or a
    # killed worker exiting) removes the file without leaving a PDF behind.
    with SpooledTemporaryFile(max_size=1024 * 1024) as single_page:
        # A reader caches resolved objects, including image streams. Close it
        # per page before OCR so those resources do not accumulate across pages.
        with path.open("rb") as source, PdfReader(source) as reader, PdfWriter() as writer:
            # Article threads can reference other pages; OCR needs this page only.
            writer.add_page(reader.pages[page_no], excluded_keys=["/B"])
            writer.write(single_page)
        del writer
        single_page.seek(0)
        return partition_pdf(
            file=single_page, strategy="hi_res", infer_table_structure=True,
            starting_page_number=page_no + 1,
        )


def _extract_scanned_page(path: Path, page_no: int, unread: list[int] | None = None) -> tuple[list[ProseBlock], list[_Table]]:
    """The text blocks, those of tables too, and the tables. A page that can't be read is added to ``unread``."""
    blocks: list[ProseBlock] = []
    tables: list[_Table] = []
    try:
        elements = _partition_scanned(path, page_no)
    except MemoryError:
        raise
    except Exception as e:
        logger.warning(f"OCR partition failed on page {page_no} of {path.name}: {e}")
        if unread is not None:
            unread.append(page_no)
        return blocks, tables
    for el in elements:
        txt = str(el).strip()
        html = getattr(getattr(el, "metadata", None), "text_as_html", None)
        if getattr(el, "category", "") == "Table" and html:
            g = _html_to_grid(html, f"page{page_no + 1}_ocr{len(tables) + 1}", page_no + 1)
            if g:
                tables.append(_table(g, page_no, txt))
                blocks.append(tables[-1].text)
                continue
        if txt:
            blocks.append(ProseBlock(text=txt, page=page_no))
    return blocks, tables


def _has_drawing(page) -> bool:
    """More than a frame or a line under a title."""
    return bool(page.images or page.curves) or len(page.lines) + len(page.rects) > 4


def extract_pdf(path: Path, progress=None) -> ExtractedPdf:
    """Single entry point. Per-page triage: digital pages via pdfplumber, scanned
    pages via OCR. Raises on hard failure (caller is fail-open).

    A table is left out of the text only if it is stored as a table with all its content.
    Whether it is shows when its parts on several pages have been put together.
    ``progress`` is told each page before it is read."""
    import pdfplumber
    from src.ingestion.reading import page_message

    digital: dict[int, list[ProseBlock]] = {}   # page -> its lines and tables
    flat: dict[int, str] = {}                   # page -> its text, if it has no lines
    scanned: dict[int, list[ProseBlock]] = {}
    heights: dict[int, float] = {}
    tables: list[_Table] = []
    methods: set[str] = set()
    unread: list[int] = []
    bare: list[int] = []
    with pdfplumber.open(str(path)) as pdf:
        count = len(pdf.pages)
        for i, page in enumerate(pdf.pages):
            if progress:
                progress(page_message(i + 1, count))
            try:
                text = page.extract_text() or ""
                if len(text.strip()) >= DIGITAL_MIN_CHARS:
                    methods.add("digital")
                    page_grids, found, guessed = _page_tables(page, i)
                    table_bboxes = [table.bbox for table in found]
                    lines = _page_layout_lines(page, i)
                    page_tables = [
                        _table(grid, i, "\n".join(line.text for line in lines if _in_table(line, bbox)), bbox, guessed)
                        for grid, bbox in zip(page_grids, table_bboxes)]
                    for table, drawn in zip(page_tables, found if not guessed else []):
                        table.columns, table.fonts = _edges(drawn), _row_fonts(page, drawn)
                    lines = [line for line in lines if not any(_in_table(line, bbox) for bbox in table_bboxes)]
                    if not lines:
                        flat[i] = _page_prose(page, table_bboxes).strip()
                    digital[i] = sorted([*lines, *(table.text for table in page_tables)], key=_reading_order)
                    heights[i] = page.height
                    tables.extend(page_tables)
                else:
                    methods.add("ocr")
                    drawn = _has_drawing(page)
                    # Triage is done; release pdfplumber caches before loading OCR.
                    page.close()
                    scanned[i], page_tables = _extract_scanned_page(path, i, unread)
                    if not scanned[i] and text.strip():
                        scanned[i] = [ProseBlock(text=text.strip(), page=i)]
                    if drawn and not scanned[i] and i not in unread:
                        bare.append(i)
                    if page_tables:  # OCR doesn't tell what is a running title, so only their order counts
                        page_tables[0].starts_page = page_tables[-1].ends_page = True
                    tables.extend(page_tables)
            finally:
                page.close()

    repeated = _repeated(digital)
    for table in tables:
        page = table.text.page
        if page in digital and not flat.get(page):
            _place(table, digital[page], heights[page], repeated)
    stitched = _stitch(tables)
    stored = {id(tables[part].text) for grid, parts in stitched if classify_sheet(grid).route == "clean"
              for part in parts if tables[part].whole}
    prose: list[ProseBlock] = []
    layout: list[ProseBlock] = []
    for i in sorted({*digital, *scanned}):
        blocks = [block for block in digital.get(i, scanned.get(i, [])) if id(block) not in stored]
        if i in scanned:
            prose.extend(blocks)
            continue
        layout.extend(blocks)
        body = "\n".join(text for text in (flat.get(i, ""), *(block.text for block in blocks)) if text).strip()
        if body:
            prose.append(ProseBlock(text=body, page=i))
    method = "mixed" if len(methods) > 1 else (methods.pop() if methods else "digital")
    return ExtractedPdf(
        prose_blocks=prose, table_grids=[grid for grid, _ in stitched], method=method,
        layout_blocks=layout, pages=count, unread=unread, bare=bare,
    )
