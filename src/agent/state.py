from __future__ import annotations
from enum import StrEnum
from typing import Annotated, TypedDict
from src.retrieval.models import Citation, RetrievedChunk


def chunk_key(chunk: RetrievedChunk) -> tuple:
    m = chunk.metadata
    return (m.doc_id, m.chunk_size_tier, m.chunk_index, m.start_char,
            m.content_type, m.figure_id)


def _merge_chunks(existing: list[RetrievedChunk], new: list[RetrievedChunk]) -> list[RetrievedChunk]:
    """Keep distinct source spans and size tiers when combining branches."""
    seen = {chunk_key(c) for c in existing}
    merged = list(existing)
    for c in new:
        key = chunk_key(c)
        if key not in seen:
            merged.append(c)
            seen.add(key)
    return merged


def _merge_warnings(existing: list[str], new: list[str]) -> list[str]:
    """Keep every step's warnings, once each. A later step never hides an earlier one's."""
    return list(dict.fromkeys([*(existing or []), *(new or [])]))


def accumulate(state: dict, update: dict) -> None:
    """Apply one step's output to a state followed from the graph's stream, the way
    the graph itself does."""
    merged = {
        "retrieved_chunks": _merge_chunks(state.get("retrieved_chunks", []), update.get("retrieved_chunks", [])),
        "warnings": _merge_warnings(state.get("warnings", []), update.get("warnings", [])),
    }
    state.update(update)
    state.update(merged)


class QueryType(StrEnum):
    PROCEDURE = "procedure"
    TROUBLESHOOTING = "troubleshooting"
    LOOKUP = "lookup"
    SWEEP = "sweep"
    ANALYTICAL = "analytical"
    CROSS_REFERENCE = "cross_reference"
    TEMPORAL = "temporal"
    METADATA = "metadata"

class AgentState(TypedDict, total=False):
    question: str
    typed_question: str | None  # the person's own words, when question is a rewritten follow-up
    chat_note: str  # what the chat adds for the step that writes the answer: format, situation
    stands_alone: bool  # question is complete, so nothing of the conversation is attached to it
    diagram_discovery: bool  # direct search/list/show of stored figures
    every_figure: bool  # the question asks for all of them, so none are searched for
    figure_total: int  # how many figures the files in scope have
    picture_to_draw: tuple | None  # (doc_id, figure_id) for a Mermaid request, () if none clearly fits
    original_question: str  # preserved across retries
    user_groups: list[str]
    query_type: QueryType | None
    reason: str
    sub_tasks: list[str]
    retrieved_chunks: Annotated[list[RetrievedChunk], _merge_chunks]
    sql_results: list[dict]
    retrieval_attempts: int
    needs_reretrieval: bool
    reformulated_query: str  # alternative query for retry
    answer: str
    citations: list[Citation]
    warnings: Annotated[list[str], _merge_warnings]
    read_in_full: list[str]  # doc_ids a broad question read to the end
    relevant_doc_ids: list[str]  # doc_ids that reading found something in
    reading: dict  # what a broad question read of every file, see reading_record
    answer_profile: dict  # immutable request snapshot of one published/draft profile
    response_kind: str  # answer, clarification, or insufficient_evidence
    conversation: list[dict]
    edition_decisions: dict
    revision_missing_details: list[str]
    technical_intent: str
    graph_retrieval_hints: list[dict]
    graph_retrieval_trace: dict
    technical_coverage: dict
    technical_context_keys: list[str]  # original passages that lead the evidence whatever their score
    preview: bool
    preview_evidence: list[dict]
    skip_graph: bool
    allowed_doc_ids: list[str]  # restrict retrieval to these doc_ids (app filter)
    left_out_doc_ids: list[str]  # files the person can open, but in an edition that answers don't use
    file_listing: dict  # the files to list when a question only asks for that
    dataset_id: int  # dataset filter for KG queries
    structured_trace: dict  # playground: structured/SQL lookup decision + result
    feedback_boosts: dict[str, float]  # {doc_id: boost} from relevance feedback, passed to final rerank
    strategy_memory: dict  # routing decision from Strategy Memory (F1 observability)
    activity: object  # optional Callable[[str, dict|None], None]: what is happening right now, for a chat app that shows it
    progress: object  # optional Callable[[str, dict|None], None]: live sub-step reporter for async-status visibility; declared so LangGraph keeps it as a state channel (no-op when absent)
