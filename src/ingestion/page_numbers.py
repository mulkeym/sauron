"""Which page of a PDF each passage is on, counted from 1 as a PDF viewer does.

The number printed on the page can differ, for example after a cover page.
"""
import asyncio
import logging
import re
import shutil
import tempfile
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

from src.ingestion.chunker import Chunk, chunk_text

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


def pdf_passages(prepared, enriched_prose: str | None, size: int, overlap: int) -> list[Chunk]:
    """The passages of a PDF, cut from its extracted prose or, without any, its plain text."""
    if enriched_prose and prepared.pdf is not None:
        blocks, joint = prepared.pdf.prose_blocks, "\n\n"
    else:
        blocks, joint = prepared.parsed.blocks, "\n"
    return (passages_with_pages([(b.text, b.page + 1) for b in blocks], joint, size, overlap)
            or chunk_text(prepared.parsed.text, size, overlap))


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

    def find(self, passage: str) -> tuple[int, int] | None:
        """The first and last page of a passage, or None if that can't be told for certain.

        Looks for stretches that occur only once in the document, then follows each
        as far as it matches. A passage can also hold a picture description, which
        isn't in the text, so there can be more than one match.
        """
        passage = _squeeze(passage)
        matches, covered = [], 0
        for i in [*range(0, len(passage) - self.PROBE, self.PROBE // 2), max(0, len(passage) - self.PROBE)]:
            probe = passage[i:i + self.PROBE]
            at = self.text.find(probe) if probe and i >= covered else -1
            if at < 0 or self.text.find(probe, at + 1) >= 0:
                continue
            start, end, stop = at, at + len(probe), i + len(probe)
            while i > 0 and start > 0 and passage[i - 1] == self.text[start - 1]:
                i, start = i - 1, start - 1
            while stop < len(passage) and end < len(self.text) and passage[stop] == self.text[end]:
                stop, end = stop + 1, end + 1
            covered = stop
            matches.append((start, end))
        if not matches:
            return None
        # Words of a picture can also appear in the text of a distant page. Real
        # matches lie close together, so keep the group that covers most.
        groups = [[m for m in matches if first[0] <= m[0] <= first[0] + len(passage)] for first in matches]
        best = max(groups, key=lambda g: sum(end - start for start, end in g))
        return self._page(min(m[0] for m in best)), self._page(max(m[1] for m in best) - 1)

    def _page(self, at):
        return self.numbers[bisect_right(self.starts, at) - 1]


def _row_page(sentence: str, grids) -> tuple[int, int] | None:
    """The page of the table row a stored sentence was made from, if that is certain.

    Such a sentence reads "Site=Example-1, Speed=10G: Cost is 40". It can leave out
    columns, but every value it gives must be a cell of the row.
    """
    said = sentence.rpartition(" — ")[2].replace("(not specified)", "")
    values = len(re.findall(r"=(?=\S)| is (?=\S)", said))
    pages = {page for grid in grids for row, page in zip(grid.rows, grid.row_pages)
             if values and values <= sum(
                 bool(re.search(rf"(?:=| is ){re.escape(cell)}(?=[,;:]| \(|$)", said))
                 for cell in (str(c).strip() for c in row) if cell)}
    return (min(pages), max(pages)) if len(pages) == 1 else None


async def fill_page_numbers(metadata_store, vector_store, *, apply: bool = False) -> list[dict]:
    """Add pages to PDFs that were loaded before Sauron kept them.

    Reads the stored originals only. No model is asked, nothing is embedded again,
    and only the page fields change. A passage whose page can't be told for certain
    is left without one. Returns a report for each document that lacks pages.
    """
    reports = []
    for doc in await metadata_store.list_documents():
        if doc.doc_type != "pdf":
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
        found = await asyncio.to_thread(_match, rows, prepared)
        report["without_page"] = len(rows) - len(found)
        if apply:
            await asyncio.to_thread(vector_store.set_pages, found)
        report["status"] = "added pages" if apply else "would add pages"
    return reports


async def _read_original(doc):
    from src.ingestion.isolation import extract_in_worker
    from src.sources.storage import OriginalStore

    def copy(target):
        stream, _ = OriginalStore().open_verified(doc.doc_id, doc.content_hash)
        with stream, target.open("wb") as out:
            shutil.copyfileobj(stream, out)
    with tempfile.TemporaryDirectory(prefix="sauron-pages-") as folder:
        path = Path(folder) / "original.pdf"
        await asyncio.to_thread(copy, path)
        # Pictures are the only part of reading a PDF that asks a model.
        return await extract_in_worker(path, doc.filename, figure_extraction_enabled=False)


def _match(rows, prepared) -> dict[str, tuple[int, int]]:
    from src.agent.quote_support import primary_text
    prose = _Pages(prepared.pdf.prose_blocks if prepared.pdf else [])
    plain = _Pages(prepared.parsed.blocks)
    grids = prepared.pdf.table_grids if prepared.pdf else []
    found = {}
    for row in rows:
        if row["chunk_size_tier"] == "table_row":
            pages = _row_page(row["text"], grids)
        else:
            text = primary_text(row["text"])
            pages = prose.find(text) or plain.find(text)
        if pages:
            found[row["id"]] = pages
    return found
