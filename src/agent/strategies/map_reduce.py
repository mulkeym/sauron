"""Map-Reduce strategy for exhaustive queries spanning many documents.

Map:    Extract relevant data from each document individually, section by section
Reduce: Combine the extractions if they are too long for the answer

This avoids the problem of dumping 100+ chunks into one LLM call
where details get lost in the noise.
"""
import asyncio
import logging
import math
import time
from itertools import chain, zip_longest

from src.agent.reading_record import shortened_again
from src.agent.state import AgentState, chunk_key
from src.agent.strategies.document_reading import (
    cite_passages, condense, labelled, read_section, sections, unread_warning,
)
from src.audit import answers
from src.citations import page_label
from src.generation.llm_client import generate, LLMConnectionError
from src.ingestion.embedder import embed_query
from src.retrieval.discovery import find_documents
from src.retrieval.feedback import get_feedback_boosts
from src.retrieval.models import RetrievedChunk, ChunkMetadata
from src.retrieval.vector_store import VectorStore

logger = logging.getLogger(__name__)

MAP_PROMPT = """Extract ONLY the information relevant to this question from the document below.
If the document contains no relevant information, respond with "NO_RELEVANT_DATA".
Be specific — include names, amounts, dates, locations, and contract numbers.
After each item, name the passage it came from, in the form [Passage 3].
A passage number is not a page number. Don't give page numbers or say they are missing: they are added afterwards.
This may be one section of a longer document, so don't comment on what is missing from it.

Question: {question}

Document ({filename}):
{content}"""

REDUCE_PROMPT = """Combine these per-document extractions into one shorter set of notes.
Include ALL items found — do not omit any. Shorten by removing repetition and extra wording.
Cite the source filename for each item, and keep the page and the [E...] reference that follow it.
Keep the result under {target} characters.

Question: {question}

Extractions:
{extractions}"""


# Query words too common to discriminate documents — interrogatives, generic
# domain vocabulary. Calendar months are handled by IDF (they end up in nearly
# every doc's metadata), so they don't need to be listed here.
_STOPWORDS = {
    "what", "which", "when", "where", "who", "whom", "whose", "did", "does",
    "the", "and", "for", "all", "any", "list", "show", "give", "find", "about",
    "contract", "contracts", "award", "awarded", "awards",
}


def _metadata_blob(metadata: dict) -> str:
    """Flatten a metadata_tags dict into one lowercase searchable string."""
    if not metadata:
        return ""
    parts = []
    for key, val in metadata.items():
        if key == "summary":
            continue
        if isinstance(val, list):
            parts.extend(str(v) for v in val)
        elif isinstance(val, str):
            parts.append(val)
    return " ".join(parts).lower()


def _query_terms(question: str) -> set[str]:
    """Significant question terms (length > 3, not stopwords)."""
    terms = {w.strip(".,?!:;\"'()").lower() for w in question.split()}
    return {t for t in terms if len(t) > 3 and t not in _STOPWORDS}


def _term_idf(query_terms, docs_metadata) -> dict:
    """IDF weight per term from how many candidate docs' metadata contain it.

    Terms in nearly every doc (e.g. 'march' against date-named files) collapse
    toward 0; rare, specific terms (entity names, identifiers) get high weight.
    """
    n = len(docs_metadata)
    if n == 0:
        return {t: 1.0 for t in query_terms}
    blobs = [_metadata_blob(m) for m in docs_metadata]
    df = {t: 0 for t in query_terms}
    for blob in blobs:
        for t in query_terms:
            if t and t in blob:
                df[t] += 1
    return {t: math.log((n + 1) / (df[t] + 1)) for t in query_terms}


def _meta_match_score(query_terms, metadata, term_idf) -> float:
    """Sum of IDF weights for query terms present in this doc's metadata."""
    blob = _metadata_blob(metadata)
    return sum(term_idf.get(t, 0.0) for t in query_terms if t and t in blob)


def _rrf_fuse(rankings, k: int = 60) -> dict:
    """Reciprocal rank fusion: merge ranked id-lists into a scale-invariant
    score, so a strong vector match and a strong metadata match are comparable
    regardless of their raw value ranges."""
    scores: dict = {}
    for ranking in rankings:
        for rank, did in enumerate(ranking):
            scores[did] = scores.get(did, 0.0) + 1.0 / (k + rank + 1)
    return scores


def _normalize_relevance(scores: dict) -> dict:
    """Scale a score dict to 0..1 by its max, so the most relevant doc reads
    ~1.0 and the rest scale proportionally. Used to give the playground and
    citations a meaningful relevance instead of the 0.0 that fetched-by-id
    chunks carry."""
    if not scores:
        return {}
    top = max(scores.values())
    if top <= 0:
        return {d: 0.0 for d in scores}
    return {d: s / top for d, s in scores.items()}


def _classify_failure(exc: Exception) -> str:
    """Whether a failed MAP call is worth retrying.

    Connection errors are transient (the endpoint may recover); timeouts and
    everything else are permanent — a timeout on an oversized doc is
    deterministic and re-running it only wastes another full timeout.
    """
    return "transient" if isinstance(exc, LLMConnectionError) else "permanent"


async def _prefilter_by_summary(summaries, question, judge, concurrency: int) -> list:
    """Keep doc_ids whose summary a cheap judge deems relevant.

    Fails open: if the judge call errors, the doc is kept rather than silently
    dropped — the full MAP pass remains the source of truth.
    """
    sem = asyncio.Semaphore(max(1, concurrency))
    doc_ids = list(summaries.keys())

    async def check(doc_id):
        async with sem:
            try:
                return doc_id, await judge(question, summaries[doc_id])
            except Exception:
                return doc_id, True  # fail open
    results = await asyncio.gather(*[check(d) for d in doc_ids])
    return [d for d, keep in results if keep]


async def _map_documents(doc_ids, map_one, concurrency: int, retry_concurrency: int, max_retries: int = 1):
    """Run ``map_one`` over ``doc_ids``, re-attempting only *transient* failures
    before returning. An id may stand for one section of a document.

    ``map_one(doc_id)`` must return a dict with a ``status`` of ``"ok"``,
    ``"empty"`` (read fine, no relevant content), or ``"failed"``. A failed
    result also carries ``failure_kind``: ``"transient"`` (worth retrying) or
    ``"permanent"`` (timeout/size-driven — never retried, since re-running it
    only wastes another full timeout). Returns ``(results, still_failed_ids)`` —
    every surviving failure is reported, never silently counted as "no data".
    """
    async def run(ids, conc):
        sem = asyncio.Semaphore(max(1, conc))

        async def bounded(did):
            async with sem:
                return await map_one(did)
        return await asyncio.gather(*[bounded(d) for d in ids])

    def _transient(rs):
        return [r["doc_id"] for r in rs if r["status"] == "failed" and r.get("failure_kind") == "transient"]

    results = await run(doc_ids, concurrency)
    by_id = {r["doc_id"]: r for r in results}

    retryable = _transient(results)
    retries = 0
    while retryable and retries < max_retries:
        retries += 1
        logger.info(f"Map-reduce: retrying {len(retryable)} transient failures (attempt {retries}) at concurrency {retry_concurrency}")
        retry_results = await run(retryable, retry_concurrency)
        for r in retry_results:
            by_id[r["doc_id"]] = r
        retryable = _transient(retry_results)

    still_failed = [doc_id for doc_id in doc_ids if by_id[doc_id]["status"] == "failed"]
    return list(by_id.values()), still_failed


async def retrieve_map_reduce(
    state: AgentState,
    vector_store: VectorStore,
    top_k: int = 500,
    schema_registry=None,
) -> dict:
    """Map-reduce: extract from each doc individually, then combine."""
    from src.config import settings as _settings
    # Start no more reading after half the time allowed, so there is still time to answer.
    read_until = time.monotonic() + _settings.async_query_timeout_seconds / 2
    question = state["question"]
    from src.agent.profiles import retrieval_limit
    top_k = retrieval_limit(state, "discovery", top_k)
    user_groups = state["user_groups"]
    doc_ids = state.get("allowed_doc_ids")

    # Step 1: Find relevant documents (same as sweep discovery)
    query_vector = await asyncio.to_thread(embed_query, question)

    # Check for date-specific query
    from src.agent.strategies.sweep import _extract_date_filter
    date_filter_docs = _extract_date_filter(question, vector_store, user_groups)
    if doc_ids is not None and date_filter_docs:
        date_filter_docs = [d for d in date_filter_docs if d in doc_ids]

    if date_filter_docs:
        logger.info(f"Map-reduce: date filter found {len(date_filter_docs)} docs mentioning the date")

    # Phase 1: Search summary embeddings for fast document discovery
    summary_results = await asyncio.to_thread(
        find_documents, vector_store, query_vector, question, user_groups=user_groups, top_k=top_k, doc_ids=doc_ids)

    candidate_doc_ids = list({c.metadata.doc_id for c in summary_results})
    doc_filenames = {c.metadata.doc_id: c.metadata.filename for c in summary_results}
    doc_scores = {}
    for c in summary_results:  # a document found by its text can match more than once
        doc_scores[c.metadata.doc_id] = max(c.score, doc_scores.get(c.metadata.doc_id, c.score))
    logger.info(f"Map-reduce: {len(candidate_doc_ids)} candidate docs from summary/xlarge search")

    # PRF: expand query with terms from top results, search again to find more docs
    try:
        from src.retrieval.prf import expand_query_with_prf
        expanded_query, expanded_vector = await expand_query_with_prf(
            question, query_vector, user_groups, vector_store, doc_ids,
        )
        if expanded_query != question:
            prf_results = vector_store.search(
                vector=expanded_vector, user_groups=user_groups,
                top_k=top_k, tier="summary", doc_ids=doc_ids,
            )
            if not prf_results:
                prf_results = vector_store.hybrid_search(
                    vector=expanded_vector, text_query=expanded_query,
                    user_groups=user_groups, top_k=top_k, tier="xlarge", doc_ids=doc_ids,
                )
            prf_new = 0
            for c in prf_results:
                if c.metadata.doc_id not in doc_scores:
                    candidate_doc_ids.append(c.metadata.doc_id)
                    doc_filenames[c.metadata.doc_id] = c.metadata.filename
                    doc_scores[c.metadata.doc_id] = c.score
                    prf_new += 1
            if prf_new:
                logger.info(f"PRF added {prf_new} new candidate docs")
    except Exception as e:
        logger.debug(f"PRF skipped: {e}")

    # Fetch feedback boosts from past similar queries
    feedback_boosts = {}
    try:
        feedback_boosts = await get_feedback_boosts(query_vector, user_groups)
    except Exception:
        pass

    # Phase 2: Also search metadata for keyword matches to catch docs that
    # vector search missed (different terminology, lower embedding similarity)
    metadata_store = None
    try:
        from src.api.routes_ingest import get_metadata_store
        metadata_store = get_metadata_store()
    except Exception:
        pass

    meta_by_id: dict = {}
    doc_relevance: dict = {}
    in_scope: set = set()
    if metadata_store:
        q_terms = _query_terms(question)
        all_docs = await metadata_store.list_documents(user_groups)
        allowed_set = set(doc_ids) if doc_ids is not None else None

        # Collect metadata for every candidate, and discover docs that vector
        # search missed but whose metadata contains a significant query term.
        existing_candidates = set(candidate_doc_ids)
        for doc in all_docs:
            if allowed_set is not None and doc.doc_id not in allowed_set:
                continue  # not in selected dataset
            in_scope.add(doc.doc_id)
            meta = getattr(doc, 'metadata_tags', {}) or {}
            if doc.doc_id not in existing_candidates:
                blob = _metadata_blob(meta)
                if not any(t in blob for t in q_terms):
                    continue  # not a vector hit and no significant term match
                candidate_doc_ids.append(doc.doc_id)
                existing_candidates.add(doc.doc_id)
                doc_filenames[doc.doc_id] = doc.filename
            meta_by_id[doc.doc_id] = meta
            doc_filenames.setdefault(doc.doc_id, doc.filename)

        # Weight query terms by rarity across the candidate set, so calendar /
        # common words (e.g. "march" against date-named files) collapse to ~0
        # while specific terms (entity names, identifiers) carry the signal.
        candidate_meta = [meta_by_id.get(did, {}) for did in candidate_doc_ids]
        term_idf = _term_idf(q_terms, candidate_meta)

        # Rank candidates two ways — vector similarity and IDF-weighted metadata
        # match — then fuse the rankings (reciprocal rank fusion) so the two
        # incomparable score scales no longer fight. A real vector hit is no
        # longer swamped by a flat metadata grant, and a metadata-only "march"
        # match scores 0 instead of the old 0.1 floor that admitted everything.
        vector_ranked = sorted(
            [d for d in candidate_doc_ids if d in doc_scores],
            key=lambda d: doc_scores[d], reverse=True,
        )
        meta_match = {
            d: _meta_match_score(q_terms, meta_by_id.get(d, {}), term_idf)
            for d in candidate_doc_ids
        }
        meta_ranked = sorted(
            [d for d in candidate_doc_ids if meta_match[d] > 0],
            key=lambda d: meta_match[d], reverse=True,
        )
        fused = _rrf_fuse([vector_ranked, meta_ranked])
        for did in candidate_doc_ids:
            fused[did] = fused.get(did, 0.0) + feedback_boosts.get(did, 0.0)

        ranked = sorted(candidate_doc_ids, key=lambda d: fused.get(d, 0.0), reverse=True)

        # Relative cutoff (no absolute floor): keep docs scoring within a
        # fraction of the top fused score; drop negative-feedback docs.
        relevant_doc_ids = []
        skipped_by_feedback = 0
        if ranked:
            top = fused.get(ranked[0], 0.0)
            threshold = top * 0.3 if top > 0 else 0.0
            for did in ranked:
                if feedback_boosts.get(did, 0) < 0:
                    skipped_by_feedback += 1
                    continue
                score = fused.get(did, 0.0)
                if score > 0 and score >= threshold:
                    relevant_doc_ids.append(did)
        if skipped_by_feedback:
            logger.info(f"Map-reduce: feedback excluded {skipped_by_feedback} previously-irrelevant docs")
        # Normalized fused score per candidate, for display/citations.
        doc_relevance = _normalize_relevance({d: fused.get(d, 0.0) for d in candidate_doc_ids})
    else:
        if feedback_boosts:
            scored = [(did, doc_scores.get(did, 0) + feedback_boosts.get(did, 0)) for did in candidate_doc_ids]
            scored.sort(key=lambda x: x[1], reverse=True)
            relevant_doc_ids = [did for did, _ in scored]
        else:
            relevant_doc_ids = candidate_doc_ids
        doc_relevance = _normalize_relevance({
            d: doc_scores.get(d, 0.0) + feedback_boosts.get(d, 0.0) for d in candidate_doc_ids
        })

    # Merge date-matched docs into the list
    if date_filter_docs:
        existing = set(relevant_doc_ids)
        for did in date_filter_docs:
            if did not in existing:
                relevant_doc_ids.append(did)
        logger.info(f"Map-reduce: {len(relevant_doc_ids)} docs after merging date filter")
    else:
        logger.info(f"Map-reduce: {len(relevant_doc_ids)} docs pass relevance threshold (from {len(candidate_doc_ids)} candidates)")
    for did in relevant_doc_ids:
        logger.info(f"  - {doc_filenames.get(did, did)}")
    warnings = []
    if passed_over := len(in_scope - set(relevant_doc_ids)):
        warnings.append(f"{passed_over} of {len(in_scope)} documents were not looked at, because the others matched the "
                        "question better. Ask about one dataset or a narrower subject to cover them.")

    # Pre-MAP relevance gate: a cheap YES/NO judgment on each doc's summary so
    # we don't spend a full extraction call on clearly-irrelevant docs. Docs
    # without a summary, and date-matched docs, bypass the gate. The gate fails
    # open, so a timed-out judgment keeps the doc for the full MAP pass.
    summaries = {}
    for did in relevant_doc_ids:
        summ = (meta_by_id.get(did) or {}).get("summary", "")
        if isinstance(summ, str) and summ.strip():
            summaries[did] = summ.strip()
    gate_exempt = set(date_filter_docs or []) | (set(relevant_doc_ids) - set(summaries))
    set_aside = {}
    if summaries:
        async def _judge(q: str, summary: str) -> bool:
            verdict = await asyncio.to_thread(
                generate,
                system_prompt="You decide whether a document could help answer a question. Reply with only YES or NO.",
                user_prompt=(
                    f"Question: {q}\n\nDocument summary:\n{summary}\n\n"
                    "Could this document contain information relevant to the question? Answer YES or NO."
                ),
                temperature=0.0,
                max_tokens=4,
                extend=False,  # a model that thinks first gives no verdict, and the document is read
            )
            return verdict.strip().upper().startswith("Y")

        gate_concurrency = max(_settings.llm_concurrency * 2, 8)
        kept = set(await _prefilter_by_summary(summaries, question, _judge, concurrency=gate_concurrency))
        before = len(relevant_doc_ids)
        set_aside = {d: doc_filenames.get(d, d) for d in relevant_doc_ids if d not in kept and d not in gate_exempt}
        relevant_doc_ids = [d for d in relevant_doc_ids if d not in set_aside]
        logger.info(f"Map-reduce: pre-MAP relevance gate kept {len(relevant_doc_ids)}/{before} docs")

    # Step 2: MAP — extract relevant data from every section of each document in parallel
    from src.retrieval.stored_tables import UNREADABLE, document_tables
    fetch_gate = asyncio.Semaphore(8)

    async def fetch(doc_id):
        async with fetch_gate:
            chunks = await asyncio.to_thread(vector_store.get_chunks_by_doc, doc_id, None, "large")
            try:
                return chunks + await document_tables(doc_id, state, vector_store, schema_registry)
            except Exception:
                logger.exception(f"The stored tables of {doc_filenames.get(doc_id, doc_id)} could not be read")
                if UNREADABLE not in warnings:
                    warnings.append(UNREADABLE)
                return chunks

    passages = dict(zip(relevant_doc_ids, await asyncio.gather(*[fetch(d) for d in relevant_doc_ids])))
    texts = {(did, i): text for did in relevant_doc_ids
             for i, text in enumerate(sections(passages[did], _settings.map_doc_char_budget))}
    totals = {did: sum(1 for d, _ in texts if d == did) for did in relevant_doc_ids}
    out_of_time = False
    activity = state.get("activity") or (lambda name, detail=None: None)
    sections_done = set()
    if texts:
        activity("reading", {"document": "", "done": 0, "total": len(texts)})
        answers.step("reading")

    async def map_section(key) -> dict:
        nonlocal out_of_time
        doc_id, index = key
        filename = passages[doc_id][0].metadata.filename
        result = {"doc_id": key, "extraction": "", "complete": False}
        if time.monotonic() >= read_until:
            out_of_time = True
            return {**result, "status": "failed", "failure_kind": "permanent"}
        part = f"{filename}, section {index + 1} of {totals[doc_id]}" if totals[doc_id] > 1 else filename

        async def extract(text):
            return await asyncio.to_thread(
                generate,
                system_prompt="You extract specific data from documents. Be thorough and precise.",
                user_prompt=MAP_PROMPT.format(question=question, filename=part, content=text),
                temperature=0.0,
                max_tokens=8192,
            )
        try:
            extraction, complete = await read_section(texts[key], extract)
            sections_done.add(key)
            activity("reading", {"document": filename, "done": len(sections_done), "total": len(texts)})
        except Exception as e:
            # A timeout/error is NOT "no data" — flag its kind so transient
            # failures are retried and permanent ones (timeouts) are reported
            # instead of being re-run into another timeout.
            kind = _classify_failure(e)
            logger.warning(f"Map {kind} failure for {part}: {e}")
            return {**result, "status": "failed", "failure_kind": kind}
        return {**result, "extraction": extraction, "complete": complete, "status": "ok" if extraction else "empty"}

    # Run MAP with a retry queue: only *transient* failures are re-attempted (at
    # full concurrency) before reduce. Permanent failures (timeouts) are reported,
    # not re-run, so a too-large section can't waste a second full timeout.
    map_results, _ = await _map_documents(
        list(texts),
        map_section,
        concurrency=_settings.llm_concurrency,
        retry_concurrency=_settings.llm_concurrency,  # full concurrency; only transient failures are retried
        max_retries=1,
    )
    by_section = {r["doc_id"]: r for r in map_results}

    from src.agent.synthesizer import NOTES_CUT, _evidence_id
    notes, read_in_full, unread, cited, files = [], [], [], {}, {}
    for did in relevant_doc_ids:
        total = totals[did]
        if not total:
            # A spreadsheet has rows instead of passages, and those are searched
            # separately. A document with nothing stored at all could not be read.
            if not await asyncio.to_thread(vector_store.get_chunks_by_doc, did, 1):
                unread.append((doc_filenames.get(did, did), 0, 1))
            continue
        name = passages[did][0].metadata.filename
        read = [by_section[did, i] for i in range(total)]
        complete = sum(r["complete"] for r in read)
        if complete == total:
            read_in_full.append(did)
        else:
            unread.append((name, complete, total))
        text = "\n\n".join(r["extraction"] for r in read if r["extraction"])
        if text:
            text, used = cite_passages(
                text, [_evidence_id(repr(chunk_key(c)), c.text) for c in passages[did]],
                [page_label(c.metadata.page, c.metadata.page_end) for c in passages[did]])
            cited[did] = [passages[did][i] for i in used]
            notes.append((name, text if complete == total else f"(Only {complete} of {total} sections were read.)\n{text}"))
        files[did] = {
            "name": name, "read": complete, "total": total, "found": bool(text),
            "passages": [repr(chunk_key(c)) for c in passages[did] if not c.original and c.text.strip()],
            "tables": [c.original for c in passages[did] if c.original]}
        logger.info(f"  {name}: read {complete}/{total} sections, {len(text):,} characters of notes")
    logger.info(f"Map-reduce: {len(notes)}/{len(relevant_doc_ids)} documents had relevant data")

    # An incomplete answer must never look like a complete one.
    if unread:
        warnings.append(unread_warning(unread, out_of_time))
        logger.warning(f"Map-reduce: {warnings[-1]}")

    # Step 3: REDUCE — combine the notes if they would leave no room for original passages
    async def combine(text, target):
        return await asyncio.to_thread(
            generate,
            system_prompt="You combine document extractions into comprehensive notes. Include ALL items — do not omit any. Cite source filenames.",
            user_prompt=REDUCE_PROMPT.format(question=question, extractions=text, target=target),
            temperature=0.0,
            max_tokens=_settings.llm_max_output_tokens,
        )

    before = notes
    notes, cut = await condense(notes, int(_settings.llm_max_context * 0.6), combine, _settings.llm_concurrency)
    if cut:
        read_in_full = []
        warnings.append(NOTES_CUT)
    elif notes != before:
        warnings.append(shortened_again([name for name, _ in before]))

    # The passages behind the notes go first in the evidence, one document at a time
    # in turn, so that every document can be cited even if they don't all fit.
    originals = [c for c in chain.from_iterable(zip_longest(*cited.values())) if c is not None]
    for c in originals:
        c.score = doc_relevance.get(c.metadata.doc_id, c.score)
    # The rest of these files comes along, as far as there is room for it.
    behind_notes = {chunk_key(c) for c in originals}
    rest = [c.model_copy(update={"whole": True, "score": doc_relevance.get(did, c.score)})
            for did in cited for c in passages[did] if chunk_key(c) not in behind_notes]

    answers.step("searching")
    return {
        "retrieved_chunks": [RetrievedChunk(
            text=labelled(name, text), score=1.0,
            metadata=ChunkMetadata(
                doc_id="map-reduce", filename=name, doc_type="synthesis",
                chunk_index=i, start_char=0, acl_groups=["ALL"],
            ),
        ) for i, (name, text) in enumerate(notes)] + originals + rest,
        "technical_context_keys": [repr(chunk_key(c)) for c in originals],
        "retrieval_attempts": state.get("retrieval_attempts", 0) + 1,
        "warnings": warnings,
        "doc_relevance": doc_relevance,
        "feedback_boosts": feedback_boosts,
        "read_in_full": read_in_full,
        "relevant_doc_ids": list(cited),
        "reading": {
            "files": files, "set_aside": set_aside, "passed_over": passed_over,
            "everything": len(files) == len(relevant_doc_ids) and not (set_aside or passed_over or unread or cut)},
    }
