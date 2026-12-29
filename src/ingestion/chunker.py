import re
from bisect import bisect_left
from dataclasses import dataclass


@dataclass
class Chunk:
    text: str
    index: int
    start_char: int


_ITEM = re.compile(r"\s*(?:[•●▪◦‣*–-]\s|\(?(?:\d{1,2}|[a-z])[.)]\s|(?:step|phase)\s+\d+\b)", re.I)
_CAPTION = re.compile(r"\s*(?:figure|table)\s+\d", re.I)
_SENTENCE_END = (".", ":", ";", "!", "?")


def _introduction(lines, first: int) -> int:
    """The line where the sentence before line ``first`` starts, at most three lines up."""
    at = first - 1
    while at > max(0, first - 3) and not lines[at - 1].group().rstrip().endswith(_SENTENCE_END):
        at -= 1
    return at


def _lists(lines, longest: int) -> list[tuple[int, int]]:
    """Start and end of each list, along with the sentence that introduces it.

    An item can run over several lines, and a caption can stand before the first one. A
    list of more than ``longest`` characters counts up to the end of its first item.
    """
    found, i = [], 1
    while i < len(lines):
        if not _ITEM.match(lines[i].group()):
            i += 1
            continue
        last, second = i, None
        for j in range(i + 1, len(lines)):
            if j - last > 6:
                break
            if _ITEM.match(lines[j].group()):
                last, second = j, second or j
        first = i
        while first > 1 and _CAPTION.match(lines[first - 1].group()):
            first -= 1
        if last > i or lines[first - 1].group().rstrip().endswith(":"):
            start, end = lines[_introduction(lines, first)].start(), last
            while (end + 1 < len(lines) and end - last < 3 and lines[end + 1].end() - start <= longest
                   and not lines[end].group().rstrip().endswith(_SENTENCE_END)):
                end += 1
            if second and lines[end].end() - start > longest:
                end = second - 1
            if lines[end].end() - start <= longest:
                found.append((start, lines[end].end()))
        i = last + 1
    return found


def chunk_text(text: str, chunk_size: int = 512, chunk_overlap: int = 50) -> list[Chunk]:
    """Cut a text into passages of about ``chunk_size`` characters.

    They end between paragraphs where possible, else between words, and each repeats the
    end of the one before it. A list that fits into a passage isn't cut apart, nor from
    the sentence that introduces it: then the next passage starts with that sentence. A
    longer list keeps at least its first item with that sentence.
    """
    # Paragraphs without the space around them, and where each one is in ``text``.
    parts, spans, sources = [], [], []
    at = source = 0
    for paragraph in text.split("\n\n"):
        body = paragraph.strip()
        if body:
            parts.append(body)
            spans.append((at, at + len(body)))
            sources.append(source + len(paragraph) - len(paragraph.lstrip()))
            at += len(body) + 2
        source += len(paragraph) + 2
    text = "\n\n".join(parts)
    lines = [line for line in re.finditer(r"[^\n]+", text) if line.group().strip()]
    line_starts = [line.start() for line in lines]
    lists = _lists(lines, chunk_size)
    list_starts = [first for first, _ in lists]
    chunks: list[Chunk] = []
    paragraph = 0  # the one that the passage starts in

    def store(start: int, end: int) -> None:
        nonlocal paragraph
        while paragraph + 1 < len(spans) and spans[paragraph + 1][0] <= start:
            paragraph += 1
        chunks.append(Chunk(text[start:end].rstrip("\n"), len(chunks), sources[paragraph] + start - spans[paragraph][0]))

    def unfinished(start: int, end: int) -> int | None:
        """Where the list or the introduction starts that would be cut apart at ``end``."""
        i = bisect_left(list_starts, end) - 1
        if i >= 0 and start <= lists[i][0] and end < lists[i][1]:
            return lists[i][0]
        if text[start:end].rstrip().endswith(":"):
            return max(start, lines[_introduction(lines, bisect_left(line_starts, end))].start())
        return None

    start = end = 0  # the passage so far
    for first, last in spans:
        too_long = last - first > chunk_size
        if end == start:
            start = end = first
        elif last - start > chunk_size:
            kept = unfinished(start, end)
            if kept is None:
                store(start, end)
                start = first if too_long else max(start, end - chunk_overlap)
                end = first if too_long else end
            else:
                if kept > start:
                    store(start, kept)
                start, too_long = kept, last - kept > chunk_size
        if too_long:  # for one passage, so cut it between words
            for space in [*(m.start() for m in re.finditer(" ", text[first:last])), last - first]:
                if first + space - start > chunk_size and end > start:
                    kept = unfinished(start, end)
                    if kept is None or kept == start:
                        store(start, end)
                        start = max(start, end - chunk_overlap)
                    else:
                        store(start, kept)
                        start = kept
                end = first + space
        end = last
    if end > start:
        store(start, end)
    return chunks
