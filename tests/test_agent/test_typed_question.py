"""A rewritten follow-up is searched for, but only the person's own words count as theirs.

A rewrite can repeat a version or a phrase from Sauron's earlier answer. That
must not choose the document edition or excuse an unsupported quotation.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agent import graph
from src.agent.followup import Asked
from src.agent.synthesizer import finalize_answer
from src.generation import rag_chain
from src.generation.rag_chain import RAGResponse
from src.retrieval.models import Citation

TYPED = 'explain step 2'
REWRITTEN = 'How do I attach the "blue template" on version 17.9?'


@pytest.mark.asyncio
async def test_typed_question_reaches_the_cache_and_the_graph(monkeypatch):
    lookup = AsyncMock(return_value=SimpleNamespace(accepted=False, query_vector=None))
    run = AsyncMock(return_value=RAGResponse(answer='x', citations=[]))
    monkeypatch.setattr(rag_chain, 'judged_cache_lookup', lookup)
    monkeypatch.setattr(graph, 'run_agent_streamed', run)
    monkeypatch.setattr('src.figures.service.answer_images', AsyncMock(return_value=[]))
    await rag_chain.agent_query(question=REWRITTEN, typed_question=TYPED, user_groups=['g'], vector_store=None,
                                schema_registry=None, metadata_store=object())
    assert lookup.await_args.args[0] == REWRITTEN and lookup.await_args.kwargs['typed_question'] == TYPED
    assert run.await_args.kwargs['question'] == REWRITTEN and run.await_args.kwargs['typed_question'] == TYPED


@pytest.mark.asyncio
@pytest.mark.parametrize('resolved, asked, typed, alone', [
    (Asked(REWRITTEN, True), REWRITTEN, TYPED, True), (Asked(TYPED, True), TYPED, TYPED, True), (Asked(TYPED, False), TYPED, TYPED, False)])
async def test_every_conversation_is_resolved_once_before_anything_else(monkeypatch, resolved, asked, typed, alone):
    lookup = AsyncMock(return_value=SimpleNamespace(accepted=False, query_vector=None))
    run = AsyncMock(return_value=RAGResponse(answer='x', citations=[]))
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr('src.agent.followup.resolve', resolve)
    monkeypatch.setattr(rag_chain, 'judged_cache_lookup', lookup)
    monkeypatch.setattr(graph, 'run_agent_streamed', run)
    monkeypatch.setattr('src.figures.service.answer_images', AsyncMock(return_value=[]))
    history = [{'role': 'user', 'content': 'How do I add an edge?'}, {'role': 'assistant', 'content': 'x' * 9000}]
    await rag_chain.agent_query(question=TYPED, conversation=history, user_groups=['g'], vector_store=None,
                                schema_registry=None, metadata_store=object())
    resolve.assert_awaited_once_with(TYPED, history)
    assert lookup.await_args.args[0] == asked and lookup.await_args.kwargs['typed_question'] == typed
    got = run.await_args.kwargs
    assert (got['question'], got['typed_question'], got['stands_alone']) == (asked, typed, alone)
    assert [len(m['content']) for m in got['conversation']] == [21, 4000]


@pytest.mark.asyncio
@pytest.mark.parametrize('resolved', [Asked(REWRITTEN, True, 'A table with Model and Price', 'Works in Oslo', ('Date', 'Model', 'Price')),
                                      Asked(TYPED, True, 'In German'), Asked(TYPED, True), Asked(TYPED, False)])
async def test_the_note_about_a_chat_reaches_the_graph_and_whoever_watches(monkeypatch, resolved):
    run, seen = AsyncMock(return_value=RAGResponse(answer='x', citations=[])), []
    monkeypatch.setattr('src.agent.followup.resolve', AsyncMock(return_value=resolved))
    monkeypatch.setattr(rag_chain, 'judged_cache_lookup', AsyncMock(return_value=SimpleNamespace(accepted=False, query_vector=None)))
    monkeypatch.setattr(graph, 'run_agent_streamed', run)
    monkeypatch.setattr('src.figures.service.answer_images', AsyncMock(return_value=[]))
    history = [{'role': 'user', 'content': 'How do I add an edge?'}]
    await rag_chain.agent_query_streamed(question=TYPED, conversation=history, user_groups=['g'], vector_store=None, schema_registry=None,
                                         metadata_store=object(), activity=lambda name, detail=None: seen.append((name, detail)))
    assert run.await_args.kwargs['chat_note'] == resolved.note(TYPED)
    assert seen == [('understood', {'typed': TYPED, 'asked': resolved})]


@pytest.mark.asyncio
async def test_the_note_is_in_the_state_of_the_graph(monkeypatch):
    states = []

    class Graph:
        async def astream(self, state, **kwargs):
            states.append(state)
            yield {}
    monkeypatch.setattr(graph, 'create_agent_graph', lambda **kwargs: Graph())
    await graph.run_agent_streamed(REWRITTEN, ['g'], None, None, typed_question=TYPED, chat_note='In German')
    await graph.run_agent_streamed(REWRITTEN, ['g'], None, None)
    assert [s['chat_note'] for s in states] == ['In German', '']


@pytest.mark.asyncio
@pytest.mark.parametrize('typed, used', [(TYPED, TYPED), (None, REWRITTEN)])
async def test_document_editions_are_chosen_from_the_typed_question(monkeypatch, typed, used):
    from src.config import settings
    from src.retrieval import query_cache
    asked = []

    async def scope(groups, store=None, **kwargs):
        asked.append(kwargs['question'])
        raise RuntimeError('far enough')
    monkeypatch.setattr('src.retrieval.query_scope.resolve_query_scope', scope)
    monkeypatch.setattr(settings, 'query_cache_mode', 'exact')
    await query_cache.judged_cache_lookup(REWRITTEN, ['g'], typed_question=typed)
    with pytest.raises(RuntimeError, match='far enough'):
        await graph.run_agent_streamed(REWRITTEN, ['g'], None, None, typed_question=typed)
    assert asked == [used, used]


def test_a_phrase_from_the_rewrite_still_needs_a_source():
    citation = Citation(doc_id='d', filename='a.pdf', doc_type='pdf', chunk_index=0, snippet='Attach a template.',
                        relevance=1.0, evidence_id='E1')
    pack = SimpleNamespace(citations=[citation], warnings=[], context='')
    answer = 'Attach the "blue template" [E1].'
    state = {'question': REWRITTEN}
    assert finalize_answer(state, answer, pack)['response_kind'] == 'answer'
    assert finalize_answer({**state, 'typed_question': TYPED}, answer, pack)['validation_reason'] == 'unsupported_quote'
