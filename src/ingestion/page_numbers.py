"""Which page of a PDF or Visio drawing each passage is on, counted from 1 as a viewer does.

The number printed on the page can differ, for example after a cover page.
"""
import asyncio
import logging
import math
import re
import tempfile
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path

from src.ingestion.chunker import Chunk, chunk_text
from src.ingestion.pdf_extract import ProseBlock

logger = logging.getLogger(__name__)


@dataclass
class PagedChunk(Chunk):
    page: int | None = None
    page_end: int | None = None


def passages_with_pages(pages: list[tuple[str, int]], joint: str, size: int, overlap: int) -> list[PagedChunk]:
    """``chunk_text`` on the pages' joined text, plus the first and last page of each passage."""
    text = joint.join(body for body, _ in pages)
    page_at, at = [], 0
    for body, _ in pages:
        page_at.append(at)
        at += len(body) + len(joint)
    # chunk_text strips every paragraph, so keep track of where each one came from.
    kept, kept_at, source_at = [], [], []
    at = source = 0
    for paragraph in text.split("\n\n"):
        body = paragraph.strip()
        if body:
            kept.append(body)
            kept_at.append(at)
            source_at.append(source + len(paragraph) - len(paragraph.lstrip()))
            at += len(body) + 2
        source += len(paragraph) + 2
    kept_text = "\n\n".join(kept)

    def page_of(position):
        i = bisect_right(kept_at, position) - 1
        return pages[bisect_right(page_at, source_at[i] + position - kept_at[i]) - 1][1]

    passages, after = [], 0
    for chunk in chunk_text(text, size, overlap):
        passage = PagedChunk(chunk.text, chunk.index, chunk.start_char)
        at = kept_text.find(chunk.text, after)
        if at >= 0:
            end = at + len(chunk.text)
            passage.page = page_of(at + len(chunk.text) - len(chunk.text.lstrip()))
            passage.page_end = page_of(at + len(chunk.text.rstrip()) - 1)
            after = max(at, end - overlap)  # the next passage repeats at most this much
        passages.append(passage)
    return passages


PAGED_TYPES = ("pdf", "vsdx")


def document_passages(prepared, enriched_prose: str | None, size: int, overlap: int) -> list[Chunk]:
    """The passages of a PDF, a drawing, a Word document or a presentation.

    Those of a PDF are cut from its extracted prose or, without any, its plain text.
    The description of a picture gets passages of its own, after those of the text: on
    its page it would stand between a sentence and the steps that belong to it. One that
    several pages repeat, such as that of a banner, is included once. The same goes for
    a table that could not be stored as one.
    """
    parsed, apart = prepared.parsed, []
    if parsed.doc_type not in PAGED_TYPES:
        figures = prepared.office.figures if prepared.office else []
        if not (figures and parsed.blocks):
            return chunk_text(enriched_prose or parsed.text or "", size, overlap)
        from src.ingestion.parser import render_document_blocks
        passages = chunk_text(render_document_blocks(parsed.blocks), size, overlap)
        apart = [(figure.description, None) for figure in figures]
    else:
        if enriched_prose and prepared.pdf is not None:
            blocks, joint = prepared.pdf.prose_blocks, "\n\n"
        else:
            blocks, joint = parsed.blocks, "\n\n" if parsed.doc_type == "vsdx" else "\n"
        pages, parted = [], False
        for block in blocks:
            if getattr(block, "content_type", "text") != "text":
                apart.append((block.text, block.page + 1))
                parted = True
                continue
            if parted and pages and pages[-1][1] == block.page + 1:
                pages[-1] = (f"{pages[-1][0]}\n{block.text}", block.page + 1)
            else:
                pages.append((block.text, block.page + 1))
            parted = False
        passages = passages_with_pages(pages, joint, size, overlap)
    included = set()
    for text, page in apart:
        about = re.sub(r"^\[Figure [^\n]*\n", "", text).strip()  # without its number
        if not about or about in included:
            continue
        included.add(about)
        for passage in chunk_text(text, size, overlap):
            passages.append(PagedChunk(passage.text, len(passages), passage.start_char, page, page))
    return passages or chunk_text(parsed.text, size, overlap)


# --- documents loaded before pages were kept ------------------------------------

def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)


class _Pages:
    """A document's text without spaces, where a passage can be looked up."""
    PROBE = 40

    def __init__(self, blocks):
        self.text, self.starts, self.numbers = "", [], []
        parts, at = [], 0
        for block in blocks:
            body = _squeeze(block.text)
            if body:
                parts.append(body)
                self.starts.append(at)
                self.numbers.append(block.page + 1)
                at += len(body)
        self.text = "".join(parts)

    def find(self, passage: str, within: tuple[int, int] | None = None) -> tuple[int, int] | None:
        """The first and last page of a passage, or None if that can't be told for certain.

        Looks for stretches that occur only once in the document, or between the pages
        given, then follows each as far as it matches. A passage can also hold a picture
        description, which isn't in the text, so there can be more than one match.
        """
        lowest, highest = 0, len(self.text)
        if within:
            edges = [*self.starts, len(self.text)]
            lowest, highest = edges[bisect_left(self.numbers, within[0])], edges[bisect_right(self.numbers, within[1])]
        passage = _squeeze(passage)
        matches, covered = [], 0
        for i in [*range(0, len(passage) - self.PROBE, self.PROBE // 2), max(0, len(passage) - self.PROBE)]:
            probe = passage[i:i + self.PROBE]
            at = self.text.find(probe, lowest, highest) if probe and i >= covered else -1
            if at < 0 or self.text.find(probe, at + 1, highest) >= 0:
                continue
            start, end, stop = at, at + len(probe), i + len(probe)
            while i > 0 and start > lowest and passage[i - 1] == self.text[start - 1]:
                i, start = i - 1, start - 1
            while stop < len(passage) and end < highest and passage[stop] == self.text[end]:
                stop, end = stop + 1, end + 1
            covered = stop
            matches.append((start, end))
        # A passage runs on in reading order, so its real matches follow each other from
        # page to page. A phrase of a picture can also be printed on a distant page. So
        # keep the chain of matches that covers most of the passage.
        chains = []
        for start, end in matches:
            first, last = self._page(start), self._page(end - 1)
            before = max((c for c in chains if c[2] <= first and (first - c[2] <= 1 or start - c[3] <= len(passage))),
                         default=(0, first, 0, 0))
            chains.append((before[0] + end - start, before[1], last, end))
        best = max(chains, default=None)
        return best and best[1:3]

    def _page(self, at):
        return self.numbers[bisect_right(self.starts, at) - 1]


def _row_page(sentence: str, grids) -> tuple[int, int] | None:
    """The page of the table row a stored sentence was made from, if that is certain.

    Such a sentence reads "Site=Example-1, Speed=10G: Cost is 40". It can leave out
    columns, but every value it gives must be a cell of the row.
    """
    said = sentence.rpartition(" — ")[2].replace("(not specified)", "")

    def is_from(row):
        rest = said
        for cell in sorted({str(c).strip() for c in row} - {""}, key=len, reverse=True):
            rest = re.sub(rf"(=| is ){re.escape(cell)}(?=[,;:]| \(|$)", r"\1", rest)
        return rest != said and not re.search(r"(?:=| is )[^\s,;:(]", rest)
    pages = {page for grid in grids for row, page in zip(grid.rows, grid.row_pages) if is_from(row)}
    return (min(pages), max(pages)) if len(pages) == 1 else None


async def fill_page_numbers(metadata_store, vector_store, *, apply: bool = False) -> list[dict]:
    """Add pages to PDFs and drawings that were loaded before Sauron kept them.

    Reads the stored originals only. No model is asked, nothing is embedded again,
    and only the page fields change. A passage whose page can't be told for certain
    is left without one. Returns a report for each document that lacks pages.
    """
    reports = []
    for doc in await metadata_store.list_documents():
        if doc.doc_type not in PAGED_TYPES:
            continue
        rows = await asyncio.to_thread(vector_store.passages_without_page, doc.doc_id)
        if not rows:
            continue
        report = {"doc_id": doc.doc_id, "filename": doc.filename, "passages": len(rows)}
        reports.append(report)
        try:
            prepared = await _read_original(doc)
        except FileNotFoundError:
            report["status"] = "no stored original"
            continue
        except Exception as e:
            logger.warning(f"Pages could not be read for {doc.doc_id}: {e}")
            report["status"] = f"original could not be read: {str(e)[:200]}"
            continue
        chunks = await asyncio.to_thread(vector_store.get_chunks_by_doc, doc.doc_id, None)
        pictures = [(c.text, c.metadata.page) for c in chunks if c.metadata.content_type == "figure" and c.metadata.page]
        found = await asyncio.to_thread(_match, rows, prepared, pictures)
        report["without_page"] = len(rows) - len(found)
        if apply:
            await asyncio.to_thread(vector_store.set_pages, found)
        report["status"] = ("no more pages can be told for certain" if not found
                            else "added pages" if apply else "would add pages")
    return reports


async def _read_original(doc):
    from src.ingestion.isolation import extract_in_worker
    from src.sources.storage import OriginalStore
    with tempfile.TemporaryDirectory(prefix="sauron-pages-") as folder:
        path = Path(folder) / f"original.{doc.doc_type}"
        await asyncio.to_thread(OriginalStore().copy, doc.doc_id, doc.content_hash, path)
        # Pictures are the only part of reading these that asks a model.
        return await extract_in_worker(path, doc.filename, figure_extraction_enabled=False)


def _match(rows, prepared, pictures=()) -> dict[str, tuple[int, int]]:
    """Pages by row ID. ``pictures`` are the stored picture descriptions and their pages."""
    from src.agent.quote_support import primary_text
    prose, plain = prepared.pdf.prose_blocks if prepared.pdf else [], prepared.parsed.blocks
    # Descriptions were written into the text of their page, so put them back there first.
    drawn = [ProseBlock(text, page - 1) for text, page in dict.fromkeys(pictures)]
    sources = [_Pages(sorted([*prose, *drawn], key=lambda block: block.page)), _Pages(prose), _Pages(plain)]
    grids = prepared.pdf.table_grids if prepared.pdf else []

    def look_up(row, within=None):
        text = primary_text(row["text"])
        return next(filter(None, (source.find(text, within) for source in sources)), None)

    found, tiers = {}, {}
    for row in rows:
        table = row["chunk_size_tier"] == "table_row"
        pages = _row_page(row["text"], grids) if table else look_up(row)
        if pages:
            found[row["id"]] = pages
        if not table:
            tiers.setdefault(row["chunk_size_tier"], []).append(row)
    # Text that is on several pages, such as a repeated picture, is placed by the
    # passages before and after it, because they were cut in reading order.
    for tier in tiers.values():
        tier.sort(key=lambda row: row["chunk_index"])
        for i, row in enumerate(tier):
            if row["id"] not in found:
                first = next((found[r["id"]][0] for r in reversed(tier[:i]) if r["id"] in found), 1)
                start, end = next((found[r["id"]] for r in tier[i + 1:] if r["id"] in found), (math.inf, math.inf))
                # It ends no later than the next passage ends, and starts no later than that starts.
                pages = look_up(row, (first, end)) or look_up(row, (first, start))
                if pages:
                    found[row["id"]] = pages
    return found
