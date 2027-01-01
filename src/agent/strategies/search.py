"""Find everything in the documents that belongs in an answer.

A fixed number of passages is too many for one question and loses items of a list for another. Scores alone
don't tell where to stop either. So the passages are put in order by how well they fit, and the model checks
them from the top until it finds nothing more:

1. The passages closest to the question are collected, by meaning and by words.
2. The reranker puts them in order.
3. The model names those with something for the answer, one batch at a time. It goes on at least to the knee,
   where the scores stop falling fast, and then until two batches in a row have nothing.
4. If some of them were far down in what step 1 collected, there may be more, and twice as many are collected.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field

from src.agent import search_record
from src.agent.state import AgentState, chunk_key
from src.audit import answers
from src.config import settings
from src.generation.llm_client import LLMConnectionError, generate
from src.ingestion.embedder import embed_queries
from src.retrieval import reranker
from src.retrieval.feedback import get_feedback_boosts
from src.retrieval.models import RetrievedChunk

logger = logging.getLogger(__name__)

BATCH = 12        # passages the model checks at once
EMPTY = 2         # batches in a row without anything, after which it stops
GIVE_UP = 3       # unusable replies in a row, after which the reranker's order has to do
NARROW = 12       # up to so many passages, more of the text around them comes along
NOTES_FROM = .6   # share of the model's input that the passages may fill before notes are made of them

SYSTEM = ("You sort passages for a search. A passage counts if it holds at least one fact or item that belongs in a complete "
          "answer to the question. A passage about something similar, but not what is asked, doesn't count.")
ASK = "Question: {question}\n\n{passages}\n\nReply only with the numbers of the passages that count, separated by commas, or NONE."


@dataclass
class Found:
    vector: list[float] = field(default_factory=list)            # of the question
    useful: list[RetrievedChunk] = field(default_factory=list)   # best first
    unsure: list[RetrievedChunk] = field(default_factory=list)   # above the knee, but the model found nothing in them
    unread: list[RetrievedChunk] = field(default_factory=list)   # above the knee, but there was no time to check them
    ranked: int = 0
    checked: int = 0
    unchecked: int = 0        # used without a check, because the model's reply was no use
    stopped: bool = False     # by the time limit
    gave_up: bool = False     # because the model's replies were no use
    fell_back: bool = False   # to the built-in reranker
    unranked: bool = False    # no reranker worked


def knee(scores: list[float]) -> int:
    """How many of the falling scores stand before the bend: the point farthest below a line from the first to the last."""
    n = len(scores)
    if n < 3:
        return n
    first, last = scores[0], scores[-1]
    below = [first + (last - first) * i / (n - 1) - score for i, score in enumerate(scores)]
    return max(1, max(range(n), key=below.__getitem__))


def _numbers(reply: str, most: int) -> set[int] | None:
    """The passages a reply names, counted from 0, or None if it can't be understood."""
    if re.match(r"\W*none\b", reply, re.I):
        return set()
    named = set()
    for first, last in re.findall(r"\b(\d+)(?:\s*[-–]\s*(\d+))?\b", reply):
        named.update(range(int(first), min(int(last or first), most) + 1))
    return {n - 1 for n in named if 0 < n <= most} or None


async def _check(question: str, passages: list[RetrievedChunk]) -> set[int] | None:
    """Which of the passages the model finds useful, counted from 0, or None if it gave no usable reply."""
    texts = "\n\n".join(f"[Passage {n}]\n{reranker.text_of(c)}" for n, c in enumerate(passages, 1))
    try:
        reply = await asyncio.to_thread(generate, system_prompt=SYSTEM, user_prompt=ASK.format(question=question, passages=texts),
                                        temperature=0.0, max_tokens=2000, brief=True)
    except LLMConnectionError:
        raise  # without a model there is no answer either
    except Exception as error:
        logger.warning("Passages could not be checked: %s", error)
        return None
    return _numbers(reply, len(passages))


async def _check_all(question, passages, at_least, until, found: Found, report) -> list[RetrievedChunk]:
    """Check the passages in this order until there is nothing more. Returns the useful ones."""
    useful, unsure, at, empty, failed = [], [], 0, 0, 0
    while at < len(passages) and not (empty >= EMPTY and at >= at_least):
        if until is not None and time.monotonic() >= until:
            found.stopped = True
            break
        if failed >= GIVE_UP:
            found.gave_up = True
            rest = passages[at:at_least]
            useful += rest
            found.unchecked += len(rest)
            break
        # Side by side as many as are needed in any case.
        needed = max(math.ceil((at_least - at) / BATCH), EMPTY - empty)
        ends = at + BATCH * min(needed, max(1, settings.llm_concurrency))
        batches = [passages[i:i + BATCH] for i in range(at, min(len(passages), ends), BATCH)]
        for batch, yes in zip(batches, await asyncio.gather(*(_check(question, batch) for batch in batches))):
            at += len(batch)
            if yes is None:
                failed += 1
                found.unchecked += len(batch)
                useful += batch
                continue
            failed, empty = 0, 0 if yes else empty + 1
            found.checked += len(batch)
            useful += [c for i, c in enumerate(batch) if i in yes]
            unsure += [c for i, c in enumerate(batch) if i not in yes]
        report(found.checked, len(found.useful) + len(useful))
    if found.stopped:
        found.unread += passages[at:at_least]
    above = {chunk_key(c) for c in passages[:at_least]}
    found.unsure += [c for c in unsure if chunk_key(c) in above]
    return useful


class _Query:
    """One way to ask for passages: the question, a part of it, or the question in more words."""

    def __init__(self, text: str, size: int):
        self.text, self.size, self.vector = text, size, None
        self.far: set = set()  # what it brought last, from the second half of its hits
        self.open = True       # whether it may have more


async def find(question: str, vector_store, user_groups, doc_ids, first: int, until: float | None,
               report=lambda checked, useful: None, parts=()) -> Found:
    """Every passage that has something for the answer.

    ``first`` is how many passages to collect to begin with, and ``until`` a time on the monotonic clock."""
    queries = [_Query(question, first), *(_Query(part, max(1, first // 4)) for part in dict.fromkeys(parts) if part != question)]
    for query, vector in zip(queries, await asyncio.to_thread(embed_queries, [q.text for q in queries])):
        query.vector = vector
    if wider := await _in_more_words(queries[0], user_groups, vector_store, doc_ids):
        queries.append(wider)
    found, seen, scored, again = Found(vector=queries[0].vector), set(), [], False

    async def collect(query) -> list[RetrievedChunk]:
        hits = await asyncio.to_thread(vector_store.hybrid_search, vector=query.vector, text_query=query.text,
                                       user_groups=user_groups, top_k=query.size, tier="medium", doc_ids=doc_ids)
        fresh = [c for c in hits if chunk_key(c) not in seen]
        seen.update(map(chunk_key, fresh))
        query.open = len(hits) >= query.size
        query.far = {chunk_key(c) for c in fresh[len(fresh) // 2:]}
        return fresh

    def rank(query, chunks) -> None:
        """A passage about one part of the question counts as much as one about all of it."""
        try:
            scores, stood_in = reranker.scores(query.text, [reranker.text_of(c) for c in chunks], vector_store.fit)
            found.fell_back |= stood_in
        except Exception as error:
            logger.exception("The passages could not be put in order: %s", error)
            found.unranked = True
            scores = [-float(place) for place in range(len(chunks))]
        for chunk, score in zip(chunks, scores):
            chunk.score = max(chunk.score, score)

    while asking := [q for q in queries if q.open]:
        fresh = []
        for query in asking:
            mine = await collect(query)
            for chunk in mine:
                chunk.score = float("-inf")
            fresh += mine
            if query.text in parts:
                await asyncio.to_thread(rank, query, mine)
        if not fresh:
            break
        await asyncio.to_thread(rank, queries[0], fresh)
        fresh.sort(key=lambda c: -c.score)
        scored += fresh
        found.ranked += len(fresh)
        useful = await _check_all(question, fresh, 0 if again else knee([c.score for c in fresh]), until, found, report)
        found.useful += useful
        logger.info("Search: %d of %d passages are useful, %d checked by the model", len(found.useful), found.ranked, found.checked)
        if found.stopped or found.gave_up:
            break
        keys = {chunk_key(c) for c in useful}
        for query in asking:
            query.open &= bool(keys & query.far) or (query is queries[0] and not again and not useful)
            query.size *= 2
        again = True
    if not (found.fell_back or found.unranked):  # the scores of two rerankers don't compare
        found.useful.sort(key=lambda c: -c.score)
    reranker.to_one(scored)
    return found


async def _in_more_words(query: _Query, user_groups, vector_store, doc_ids) -> _Query | None:
    """The question together with words from the best documents, if that is switched on."""
    from src.retrieval.prf import expand_query_with_prf
    try:
        text, vector = await expand_query_with_prf(query.text, query.vector, user_groups, vector_store, doc_ids)
    except Exception as error:
        logger.warning("The search with more words failed: %s", error)
        return None
    if text == query.text:
        return None
    wider = _Query(text, max(1, query.size // 4))
    wider.vector = vector
    return wider


async def retrieve(state: AgentState, vector_store, *, may_summarize: bool = True) -> dict:
    """What the documents say about the question, for the step that writes the answer.

    Instructions and commands have to come from the documents word for word, so no notes are made for them."""
    from src.agent.profiles import retrieval_limit
    from src.agent.quote_support import primary_text
    from src.agent.strategies.notes import make_notes
    from src.agent.strategies.technical import retrieval_question, retrieval_subject
    from src.retrieval.dates import documents_of_date
    began = time.monotonic()
    until = began + settings.search_time_limit_seconds if settings.search_time_limit_seconds else None
    question, user_groups, doc_ids = retrieval_question(state), state["user_groups"], state.get("allowed_doc_ids")
    if not any(d.get("revision") for d in state.get("edition_decisions", {}).values()):
        if of_date := await asyncio.to_thread(documents_of_date, question, user_groups):
            doc_ids = [d for d in of_date if doc_ids is None or d in doc_ids]
    activity = state.get("activity") or (lambda name, detail=None: None)
    answers.step("reading")
    found = await find(question, vector_store, user_groups, doc_ids, retrieval_limit(state, "search", 120), until,
                       lambda checked, useful: activity("checked", {"checked": checked, "useful": useful}),
                       [retrieval_subject(part) for part in state.get("sub_tasks") or [] if part != state["question"]])

    notes, warnings, useful = [], [], found.useful
    if may_summarize and not found.stopped and sum(len(primary_text(c.text)) for c in useful) > NOTES_FROM * settings.llm_max_context:
        notes, useful, warnings = await make_notes(question, useful, until, activity)
    answers.step("searching")
    # A few of the best others come along, in case the model was wrong about them. More would only distract.
    others = found.unread + found.unsure[:max(BATCH, len(useful))]
    unsure = [c.model_copy(update={"unsure": bool(useful)}) for c in others]
    around = [] if notes else await asyncio.to_thread(_around, useful, state, vector_store, doc_ids)
    try:
        boosts = await get_feedback_boosts(found.vector, user_groups)
    except Exception as error:
        logger.warning("What was learned from earlier questions could not be used: %s", error)
        boosts = {}
    record = {"files": None if doc_ids is None else len(doc_ids), "ranked": found.ranked, "checked": found.checked,
              "unchecked": found.unchecked, "stopped": found.stopped, "fell_back": found.fell_back,
              "unranked": found.unranked, "limit": settings.search_time_limit_seconds,
              "useful": len(useful), "names": list(dict.fromkeys(c.metadata.filename for c in useful)),
              "in_notes": [repr(chunk_key(c)) for c in useful] if notes else []}
    return {
        "retrieved_chunks": notes + useful + around + unsure,
        "technical_context_keys": [repr(chunk_key(c)) for c in useful],
        "relevant_doc_ids": list(dict.fromkeys(c.metadata.doc_id for c in useful)),
        "search": record,
        "retrieval_attempts": state.get("retrieval_attempts", 0) + 1,
        "feedback_boosts": boosts,
        "warnings": search_record.notices(record) + warnings,
    }


def _around(useful, state, vector_store, doc_ids) -> list[RetrievedChunk]:
    """The text around the passages of a narrow question. A list gets the passages next to each one later."""
    from src.agent.profiles import retrieval_limit
    if not useful or len(useful) > NARROW:
        return []
    try:
        if settings.technical_structure_enabled and any(c.metadata.section_id for c in useful):
            wider = vector_store.expand_sections(useful, state["user_groups"], doc_ids, max_chars=settings.technical_section_max_chars)
        else:
            wider = vector_store.neighbours(useful, retrieval_limit(state, "window", 2))
    except Exception as error:
        logger.warning("The text around the passages found could not be read: %s", error)
        return []
    known = {chunk_key(c) for c in useful}
    return [c.model_copy(update={"beside": True}) for c in wider if chunk_key(c) not in known]
