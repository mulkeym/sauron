from dataclasses import dataclass, field

from src.audit import answers
from src.citations import page_label
from src.ingestion.embedder import embed_query
from src.generation.llm_client import generate
from src.retrieval.models import Citation, RetrievedChunk
from src.retrieval.vector_store import VectorStore
from src.retrieval.query_cache import judged_cache_lookup, cache_store

SYSTEM_PROMPT = """You are a knowledgeable assistant that answers questions based on provided context documents.
Rules:
- Only answer based on the provided context. Do not use outside knowledge.
- Cite your sources using [N] notation, where N corresponds to the context chunk number.
- If the context does not contain enough information to answer, say so clearly.
- Be concise and accurate."""

USER_PROMPT_TEMPLATE = """Context:
{context}

Question: {question}

Answer the question based only on the context above. Cite sources using [N] notation."""


@dataclass
class RAGResponse:
    answer: str
    citations: list[Citation]
    cached: bool = False
    cached_query: str | None = None
    query_type: str = ""
    warnings: list[str] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)


def rag_query(question, user_groups, vector_store, top_k=10):
    query_vector = embed_query(question)
    chunks = vector_store.search(vector=query_vector, user_groups=user_groups, top_k=top_k)
    if not chunks:
        return RAGResponse(
            answer="I could not find any relevant information in the documents you have access to.",
            citations=[],
        )
    context_parts = []
    for i, chunk in enumerate(chunks, 1):
        source = f"[{i}] {chunk.metadata.filename}"
        if chunk.metadata.page is not None:
            source += f", {page_label(chunk.metadata.page, chunk.metadata.page_end)}"
        if chunk.metadata.figure_id:
            source += f", figure {chunk.metadata.figure_id}"
        if chunk.metadata.slide is not None:
            source += f", slide {chunk.metadata.slide}"
        context_parts.append(f"{source}:\n{chunk.text}")
    context = "\n\n".join(context_parts)
    user_prompt = USER_PROMPT_TEMPLATE.format(context=context, question=question)
    from src.generation.reasoning import answer_generation_kwargs
    answer = generate(system_prompt=SYSTEM_PROMPT, user_prompt=user_prompt, **answer_generation_kwargs())
    citations = [
        Citation(
            doc_id=c.metadata.doc_id,
            filename=c.metadata.filename,
            doc_type=c.metadata.doc_type,
            chunk_index=c.metadata.chunk_index,
            page=c.metadata.page,
            page_end=c.metadata.page_end,
            snippet=c.text[:200],
            relevance=c.score,
            figure_id=c.metadata.figure_id,
            section_title=c.metadata.section_title,
            caption=c.metadata.caption,
            slide=c.metadata.slide,
        )
        for c in chunks
    ]
    return RAGResponse(answer=answer, citations=citations)


async def agent_query_streamed(
    question: str, user_groups: list[str], vector_store, schema_registry,
    metadata_store=None, step_callback=None, skip_cache: bool = False,
    session_headers=None, agent_id: str | None = None, session_id: str | None = None, conversation=None,
    typed_question: str | None = None, activity=None, dataset_ids=None,
) -> RAGResponse:
    """Answer a question, reporting each step. With ``dataset_ids``, only documents of these datasets are used.

    A ``conversation`` is used once, to work out what the message asks for. From then on
    ``question`` is the complete one and ``typed_question`` what the person wrote. Only their
    own words choose document editions and excuse quotes. ``activity`` is told how the message
    was understood.
    """
    from src.agent.followup import Asked, resolve
    from src.generation.llm_client import llm_session
    from src.retrieval.index_model import require_ready
    require_ready()
    from src.agent.profiles import active_snapshot
    answer_profile = active_snapshot()
    with llm_session(headers=session_headers, agent_id=agent_id, session_id=session_id):
        asked = Asked(question, typed_question is not None)
        if conversation and typed_question is None:
            typed_question = question
            asked = await resolve(question, conversation)
            question = asked.question
            if activity is not None:
                activity("understood", {"typed": typed_question, "asked": asked})
            conversation = [{**m, "content": m["content"][:4000]} for m in conversation]
        result = await _agent_query_streamed_bound(
            question=question, user_groups=user_groups, vector_store=vector_store,
            schema_registry=schema_registry, metadata_store=metadata_store,
            step_callback=step_callback, skip_cache=skip_cache, answer_profile=answer_profile, conversation=conversation,
            typed_question=typed_question, stands_alone=asked.stands_alone,
            chat_note=asked.note(typed_question or question), activity=activity, dataset_ids=dataset_ids,
        )

        from src.figures.service import answer_images
        if metadata_store is None:
            from src.api.routes_ingest import get_metadata_store
            metadata_store = get_metadata_store()
        result.images = await answer_images(question, result.citations, user_groups, metadata_store, answer_profile)
        from src.figures.service import every_diagram_question, image_policy
        if (image_policy(question, answer_profile) and any(c.figure_id for c in result.citations) and not result.images
                and not every_diagram_question(question)):  # A list of all of them shows none on purpose.
            result.warnings.append("The cited diagram image is unavailable; its indexed description is included in the evidence.")
        answers.sent(result.citations, result.warnings, result.images)
        return result


async def _agent_query_streamed_bound(
    question: str, user_groups: list[str], vector_store, schema_registry,
    metadata_store=None, step_callback=None, skip_cache: bool = False, answer_profile=None, conversation=None,
    typed_question: str | None = None, stands_alone: bool = False, chat_note: str = "", activity=None, dataset_ids=None,
) -> RAGResponse:
    from src.agent.profiles import active_snapshot
    answer_profile = answer_profile or active_snapshot()
    # Surface the cache lookup as the first observable step. It runs before the
    # graph, so it is not a graph node — emit it explicitly (the spec's data flow
    # lists "checking cache" as a step callers should see).
    if step_callback is not None:
        step_callback("cache_check")
    # Shared cache decision (embed -> lookup -> LLM applicability judge) — same
    # path the admin playground uses, so the two cannot diverge.
    decision = await judged_cache_lookup(question, user_groups, skip_cache=skip_cache, metadata_store=metadata_store, answer_profile=answer_profile, conversation=conversation, typed_question=typed_question, dataset_ids=dataset_ids)
    if decision.accepted:
        cached = decision.cached
        citations = [Citation(**c) for c in cached.get("citations", [])]
        answers.made({"response_kind": "answer"})  # Only complete answers are kept.
        return RAGResponse(answer=cached["answer"], citations=citations,
                           cached=True, cached_query=cached.get("cached_query"), query_type="cache")

    # run_agent_streamed is imported lazily to avoid a circular import: src.agent.graph
    # imports RAGResponse from this module. Tests patch src.agent.graph.run_agent_streamed.
    from src.agent.graph import run_agent_streamed
    result = await run_agent_streamed(
        question=question, user_groups=user_groups, vector_store=vector_store,
        schema_registry=schema_registry, metadata_store=metadata_store,
        step_callback=step_callback,
        answer_profile=answer_profile, conversation=conversation, typed_question=typed_question,
        stands_alone=stands_alone, chat_note=chat_note, dataset_ids=dataset_ids,
        **({"activity": activity} if activity is not None else {}),
    )

    if decision.query_vector is not None and not result.warnings:
        try:
            citation_dicts = [c.model_dump() for c in result.citations]
            source_ids = list({c.doc_id for c in result.citations})
            cache_store(
                query_text=question, query_vector=decision.query_vector,
                answer=result.answer, citations=citation_dicts,
                user_groups=user_groups, source_doc_ids=source_ids, scope_revision=decision.scope_revision,
            )
        except Exception:
            pass

    return result


async def agent_query(
    question: str, user_groups: list[str], vector_store, schema_registry,
    metadata_store=None, skip_cache: bool = False,
    session_headers=None, agent_id: str | None = None, session_id: str | None = None, conversation=None,
    typed_question: str | None = None,
) -> RAGResponse:
    return await agent_query_streamed(
        question=question, user_groups=user_groups, vector_store=vector_store,
        schema_registry=schema_registry, metadata_store=metadata_store,
        step_callback=None, skip_cache=skip_cache,
        session_headers=session_headers, agent_id=agent_id, session_id=session_id, conversation=conversation,
        typed_question=typed_question,
    )
