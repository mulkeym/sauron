"""Read whole documents with the model, however long they are.

A document too long for one request is read in sections, and notes too long for
the answer are combined into shorter ones. Each note names the passage it came
from, so the answer can cite and quote the original. Whatever could not be read or
kept is reported, so an incomplete reading never looks like a complete one.
"""
import asyncio
import logging
import re

from src.generation.llm_client import LLMConnectionError, LLMOutputLimitError

logger = logging.getLogger(__name__)

NO_DATA = "NO_RELEVANT_DATA"
CUT = "\n... [cut short]"
SEVERAL = "Several documents"


def split_text(text: str, limit: int) -> list[str]:
    """Pieces of at most ``limit`` characters, cut at a line or word end where there is one."""
    limit = max(1, limit)
    pieces = []
    while len(text) > limit:
        cut = max(text.rfind("\n", limit // 2, limit), 0) or max(text.rfind(" ", limit // 2, limit), 0) or limit
        pieces.append(text[:cut])
        text = text[cut:].lstrip()
    if text.strip():
        pieces.append(text)
    return pieces


def group(texts, limit: int) -> list[str]:
    """Join texts in order into as few parts of at most ``limit`` characters as they fit in."""
    parts = []
    for text in texts:
        for piece in split_text(text, limit):
            if parts and len(parts[-1]) + 2 + len(piece) <= limit:
                parts[-1] += "\n\n" + piece
            else:
                parts.append(piece)
    return parts


def sections(chunks, limit: int) -> list[str]:
    """A document's passages as parts the model can read, each marked with its number."""
    from src.agent.quote_support import primary_text
    marked = []
    for number, chunk in enumerate(chunks, 1):
        marker = f"[Passage {number}]\n"
        # Without the document summary that ingestion repeats on every passage.
        text = f"Table: {chunk.metadata.caption}\n{chunk.original}" if chunk.original else primary_text(chunk.text)
        marked += [marker + piece for piece in split_text(text, limit - len(marker))]
    return group(marked, limit)


def halves(text: str) -> list[str]:
    """Two smaller parts of a section, between passages where possible, still marked."""
    middle = len(text) // 2
    starts = [m.start() for m in re.finditer(r"\n\n\[Passage \d+\]\n", text)]
    if starts:
        cut = min(starts, key=lambda at: abs(at - middle))
        return [text[:cut], text[cut + 2:]]
    marker = re.match(r"\[Passage \d+\]\n|", text).group()
    return [marker + piece for piece in split_text(text[len(marker):], middle + 1)]


def cite_passages(notes: str, evidence_ids: list[str], pages=()) -> tuple[str, list[int]]:
    """Turn ``[Passage 3]`` into the page and evidence ID of the third passage. A number
    that was never given is dropped. Returns the notes and the indexes of the passages."""
    used = []

    def replace(match):
        numbers = []
        for first, last in re.findall(r"(?<!page )\b(\d+)(?: ?[-–] ?(\d+))?", match.group(), re.I):
            span = range(int(first), int(last or first) + 1)
            numbers += span if len(span) <= 20 else [int(first)]
        known = [n - 1 for n in dict.fromkeys(numbers) if 0 < n <= len(evidence_ids)]
        used.extend(known)
        return " ".join((f"({pages[i]}) " if pages and pages[i] else "") + f"[{evidence_ids[i]}]" for i in known)
    notes = re.sub(r"\[Passages? \d[^\[\]\n]{0,200}\]", replace, notes)
    return notes, list(dict.fromkeys(used))


async def read_section(text: str, ask, *, splits: int = 2) -> tuple[str, bool]:
    """Notes on one section, and whether all of it was read.

    ``ask(text)`` returns the model's notes. If it runs out of room for them, the
    section is read in smaller parts. A failure of the whole section is raised.
    """
    try:
        reply = (await ask(text)).strip()
    except LLMOutputLimitError:
        if not splits:
            raise
        return await _read_parts(halves(text), ask, splits - 1)
    if reply.lstrip("\"'`*#.- \n").startswith(NO_DATA):
        return "", True
    return reply, True


async def _read_parts(parts, ask, splits):
    notes, complete, failure = [], True, None
    for part in parts:
        try:
            found, whole = await read_section(part, ask, splits=splits)
        except LLMConnectionError:
            raise  # worth reading the whole section again
        except Exception as e:
            logger.warning(f"Part of a section could not be read: {e}")
            found, whole, failure = "", False, e
        notes.append(found)
        complete = complete and whole
    combined = "\n".join(n for n in notes if n)
    if failure and not combined:
        raise failure
    return combined, complete


def labelled(name: str, notes: str) -> str:
    return f"[{name}]:\n{notes}"


async def condense(notes: list[tuple[str, str]], limit: int, combine, concurrency: int):
    """Make ``(document name, notes)`` pairs fit in ``limit`` characters.

    ``combine(text, target)`` returns a shorter version of several notes. This is
    repeated while it helps. Returns the notes, and whether any text had to be cut.
    """
    gate = asyncio.Semaphore(max(1, concurrency))

    async def shorten(batch, target):
        async with gate:
            try:
                return (await combine(batch, target)).strip() or batch
            except Exception as e:
                logger.warning(f"Notes could not be combined, keeping them as they are: {e}")
                return batch

    def size(pairs):
        return sum(len(labelled(*pair)) + 2 for pair in pairs)

    for _ in range(3):
        if size(notes) <= limit:
            return notes, False
        pieces = [labelled(name, piece) for name, text in notes for piece in split_text(text, limit - len(name) - 4)]
        batches = group(pieces, limit)
        logger.info(f"Reading notes: combining {size(notes):,} characters in {len(batches)} batches")
        names = {name for name, _ in notes}
        name = names.pop() if len(names) == 1 else SEVERAL
        target = int(limit * 0.9 / len(batches))
        shorter = [(name, t) for t in await asyncio.gather(*[shorten(b, target) for b in batches])]
        if size(shorter) >= size(notes):
            break
        notes = shorter
    if size(notes) <= limit:
        return notes, False
    share = max(0.0, limit / size(notes))
    return [(name, text[:max(0, int(len(labelled(name, text)) * share) - len(labelled(name, CUT)) - 2)] + CUT)
            for name, text in notes], True


def unread_warning(unread: list[tuple[str, int, int]], out_of_time: bool) -> str:
    """Name the documents that were not read to the end, as ``(name, sections read, sections)``."""
    if not unread:
        return ""
    shown = ", ".join(f"{name} ({read} of {total} sections read)" if read else f"{name} (not read)"
                      for name, read, total in unread[:10])
    if len(unread) > 10:
        shown += f" and {len(unread) - 10} more"
    return (f"Not everything was read, so this answer may be incomplete: {shown}."
            + (" Reading stopped to leave time for the answer." if out_of_time else "")
            + f" Ask about {'this file' if len(unread) == 1 else 'one of these files'} alone to cover the rest.")
