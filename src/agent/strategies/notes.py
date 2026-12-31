"""Notes on passages that are too long together for the answer.

The model reads them file by file and writes down what they say about the question. If the notes are still
too long, they are combined. Every note names its passage, so the answer can cite and quote the original.
"""
from __future__ import annotations

import asyncio
import logging
import time
from itertools import chain, zip_longest

from src.agent.search_record import shortened_again
from src.agent.state import chunk_key
from src.agent.strategies.document_reading import (
    cite_passages, condense, labelled, read_section, sections, unread_warning,
)
from src.citations import page_label
from src.config import settings
from src.generation.llm_client import LLMConnectionError, generate
from src.retrieval.models import ChunkMetadata, RetrievedChunk

logger = logging.getLogger(__name__)

READ = """Extract ONLY the information relevant to this question from the passages below.
If they contain no relevant information, respond with "NO_RELEVANT_DATA".
Be specific — include names, amounts, dates, locations, and contract numbers.
After each item, name the passage it came from, in the form [Passage 3].
A passage number is not a page number. Don't give page numbers or say they are missing: they are added afterwards.
These are passages from a longer document, so don't comment on what is missing from it.

Question: {question}

Document ({filename}):
{content}"""

COMBINE = """Combine these per-document extractions into one shorter set of notes.
Include ALL items found — do not omit any. Shorten by removing repetition and extra wording.
Cite the source filename for each item, and keep the page and the [E...] reference that follow it.
Keep the result under {target} characters.

Question: {question}

Extractions:
{extractions}"""


async def make_notes(question: str, passages: list[RetrievedChunk], until: float | None, activity):
    """Returns the notes, the passages in the order in which they should back them, and warnings.

    ``until`` is a time on the monotonic clock. No reading starts after it."""
    from src.agent.synthesizer import NOTES_CUT, _evidence_id
    files: dict[str, list[RetrievedChunk]] = {}
    for c in passages:
        files.setdefault(c.metadata.doc_id, []).append(c)
    names = {doc_id: some[0].metadata.filename for doc_id, some in files.items()}
    texts = {}
    for doc_id, some in files.items():
        some.sort(key=lambda c: (c.metadata.chunk_index, c.metadata.start_char))
        texts.update({(doc_id, i): text for i, text in enumerate(sections(some, settings.map_doc_char_budget))})
    gate, done, late = asyncio.Semaphore(max(1, settings.llm_concurrency)), 0, False
    activity("reading", {"document": "", "done": 0, "total": len(texts)})

    async def read(key) -> tuple[str, bool]:
        nonlocal done, late

        async def ask(text):
            return await asyncio.to_thread(
                generate, system_prompt="You extract specific data from documents. Be thorough and precise.",
                user_prompt=READ.format(question=question, filename=names[key[0]], content=text), temperature=0.0, max_tokens=8192)
        async with gate:
            for attempt in range(2):
                if until is not None and time.monotonic() >= until:
                    late = True
                    return "", False
                try:
                    result = await read_section(texts[key], ask)
                    done += 1
                    activity("reading", {"document": names[key[0]], "done": done, "total": len(texts)})
                    return result
                except LLMConnectionError as error:  # may pass
                    logger.warning("Notes on %s: %s", names[key[0]], error)
                except Exception as error:
                    logger.warning("Notes on %s failed: %s", names[key[0]], error)
                    break
            return "", False

    read_parts = dict(zip(texts, await asyncio.gather(*map(read, texts))))
    notes, unread, cited = [], [], {}
    for doc_id, some in files.items():
        parts = [part for key, part in read_parts.items() if key[0] == doc_id]
        complete = sum(whole for _, whole in parts)
        if complete < len(parts):
            unread.append((names[doc_id], complete, len(parts)))
        text, used = cite_passages("\n\n".join(t for t, _ in parts if t),
                                   [_evidence_id(repr(chunk_key(c)), c.text) for c in some],
                                   [page_label(c.metadata.page, c.metadata.page_end) for c in some])
        cited[doc_id] = [some[i] for i in used]
        if text:
            notes.append((names[doc_id], text if complete == len(parts) else f"(Only {complete} of {len(parts)} sections were read.)\n{text}"))
    warnings = [unread_warning(unread, late)] if unread else []

    async def combine(text, target):
        return await asyncio.to_thread(
            generate, system_prompt="You combine document extractions into comprehensive notes. Include ALL items — do not omit any. Cite source filenames.",
            user_prompt=COMBINE.format(question=question, extractions=text, target=target), temperature=0.0,
            max_tokens=settings.llm_max_output_tokens)
    before = notes
    notes, cut = await condense(notes, int(settings.llm_max_context * .6), combine, settings.llm_concurrency)
    if cut:
        warnings.append(NOTES_CUT)
    elif notes != before:
        warnings.append(shortened_again([name for name, _ in before]))

    # The passages behind the notes go first, one file at a time in turn, so that every file can be cited
    # even if they don't all fit. The others follow, as far as there is room.
    behind = [c for c in chain.from_iterable(zip_longest(*cited.values())) if c is not None]
    known = {chunk_key(c) for c in behind}
    return [RetrievedChunk(text=labelled(name, text), score=1.0, metadata=ChunkMetadata(
        doc_id="map-reduce", filename=name, doc_type="synthesis", chunk_index=i, start_char=0, acl_groups=["ALL"],
    )) for i, (name, text) in enumerate(notes)], behind + [c for c in passages if chunk_key(c) not in known], warnings
