from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from src.figures.service import diagram_discovery_question
from src.agent.graph import create_agent_graph
from src.agent.state import QueryType
from src.retrieval.models import RetrievedChunk, ChunkMetadata
from src.retrieval.query_scope import QueryScope


@pytest.mark.parametrize('q', ['list the diagrams for sdwan', 'can you show me a architectual diagram for sdwan?',
    'Please find the network topology diagram', 'do you have diagrams?', 'what diagrams do you have?', 'show a Venn diagram',
    'do we have any figures related to sdwan?\n', 'Do I have any diagrams for SD-WAN?',
    'Have we got diagrams for sdwan?', 'Are any diagrams available for sdwan?',
    'Which network diagrams are available?', 'Do the documents contain any diagrams?',
    'can you show me images for sdwan?'])
def test_discovery_intent(q):
    assert diagram_discovery_question(q)


@pytest.mark.parametrize('q', ['Explain the arrows in this diagram', 'Compare these topology diagrams',
    'List the steps in the diagram', 'What does this diagram mean?', 'How do I configure SD-WAN?',
    'Show the differences between these diagrams', 'Describe the topology'])
def test_explanation_remains_normal_answer(q):
    assert not diagram_discovery_question(q)


@pytest.mark.asyncio
@pytest.mark.parametrize('question', ['list the diagrams for sdwan', 'do we have any figures related to sdwan?\n'])
@pytest.mark.parametrize('has_access', [True, False])
async def test_diagram_discovery_bypasses_llm_and_catalog(monkeypatch, has_access, question):
    from src.agent import graph as graph_module
    from src.agent import synthesizer
    from src.figures import service
    from src.retrieval import query_scope
    from src.generation import reasoning
    scope = QueryScope(('d1',) if has_access else (), 'revision')
    monkeypatch.setattr(query_scope, 'resolve_query_scope', AsyncMock(return_value=scope))
    classifier = AsyncMock(side_effect=AssertionError('No model classification for diagram browsing'))
    monkeypatch.setattr(graph_module, '_classify_node_factory', lambda registry: classifier)
    monkeypatch.setattr(graph_module, '_lookup_then_structured', AsyncMock(side_effect=AssertionError('No catalog/text lookup')))
    monkeypatch.setattr(synthesizer, 'generate', MagicMock(side_effect=AssertionError('No generated answer for a figure list')))
    monkeypatch.setattr(reasoning, 'answer_generation_kwargs', MagicMock(side_effect=AssertionError('No provider capability request')))
    chunk = RetrievedChunk(text='Diagram: branch hub topology', score=.03, metadata=ChunkMetadata(
        doc_id='d1', filename='sdwan.pdf', doc_type='pdf', acl_groups=['team'],
        chunk_index=1, start_char=0, content_type='figure', figure_id='p2-fig-001', page=2))
    async def search(*args, **kwargs):
        assert kwargs['allowed_doc_ids'] == list(scope.doc_ids)
        assert args[1] == ['team']
        return [chunk, chunk] if has_access else []
    monkeypatch.setattr(service, 'search_chunks', search)
    monkeypatch.setattr(service, 'authorized_figure', AsyncMock(return_value=(SimpleNamespace(), {})))
    monkeypatch.setattr(service, 'reference', lambda *a: {'filename': 'sdwan.pdf', 'caption': '', 'source_text': '', 'description': 'hub'})
    vs = MagicMock()
    store = SimpleNamespace(list_figures=AsyncMock(return_value=[{'doc_id': 'd1', 'figure_id': f'f{i}'} for i in range(12)]))
    graph = create_agent_graph(vs, MagicMock(), store)
    result = await graph.ainvoke({'question':question, 'user_groups':['team'], 'retrieved_chunks':[]})
    classifier.assert_not_called()
    vs.rerank_chunks.assert_not_called()
    vs.fit.assert_not_called()  # one picture needs no order
    assert result['diagram_discovery'] and result['query_type'] == QueryType.LOOKUP
    if has_access:
        assert len(result['citations']) == 1
        assert result['citations'][0].figure_id == 'p2-fig-001'
        assert 'This is the stored figure that fits your request best, of 12 in your files.' in result['answer']
    else:
        assert result['citations'] == [] and 'No stored figures' in result['answer']


@pytest.fixture
def pictures(monkeypatch):
    """Three stored pictures. The search puts the wrong one first, because each passage repeats its file's summary."""
    from src.agent import graph as graph_module, synthesizer
    from src.config import settings
    from src.figures import service
    from src.retrieval import query_scope
    monkeypatch.setattr(settings, 'rerank_final_enabled', True)
    monkeypatch.setattr(query_scope, 'resolve_query_scope', AsyncMock(return_value=QueryScope(('d1',), 'revision')))
    monkeypatch.setattr(graph_module, '_classify_node_factory', lambda registry: AsyncMock(side_effect=AssertionError('No model')))
    monkeypatch.setattr(synthesizer, '_source_urls', lambda ids: {})
    own = {'fonts': dict(caption='Fonts', source_text='Shape 1: Font', description=''),
           'start': dict(caption='Start sequence', source_text='', description='Ten steps'),
           'hub': dict(caption='', source_text='', description='A hub and two branches')}
    monkeypatch.setattr(service, 'search_chunks', AsyncMock(return_value=[RetrievedChunk(
        text=f'Summary: the start sequence\n{name}', score=.03 - i / 1000, metadata=ChunkMetadata(
            doc_id='d1', filename='guide.pdf', doc_type='pdf', acl_groups=['team'], chunk_index=i, start_char=0,
            content_type='figure', figure_id=name)) for i, name in enumerate(own)]))
    monkeypatch.setattr(service, 'authorized_figure', AsyncMock(
        side_effect=lambda doc, figure, *a: (SimpleNamespace(filename='guide.pdf'), {'figure_id': figure})))
    monkeypatch.setattr(service, 'reference', lambda doc, figure: {'filename': doc.filename, **own[figure['figure_id']]})

    async def listed(vector_store):
        store = SimpleNamespace(list_figures=AsyncMock(return_value=[{}] * 12))
        result = await create_agent_graph(vector_store, MagicMock(), store).ainvoke(
            {'question': 'Show me the start sequence diagram', 'user_groups': ['team'], 'retrieved_chunks': []})
        return [c.figure_id for c in result['citations']], result
    return listed


@pytest.mark.asyncio
async def test_found_diagrams_are_put_in_order_by_their_own_words(pictures):
    fit = MagicMock(return_value=[.01, .9, .02])
    order, result = await pictures(SimpleNamespace(fit=fit))
    assert order == ['start', 'hub', 'fonts']
    fit.assert_called_once_with('Show me the start sequence diagram', [
        'guide.pdf\nFonts\nShape 1: Font', 'guide.pdf\nStart sequence\nTen steps', 'guide.pdf\nA hub and two branches'])
    assert result['citations'][0].snippet == 'Summary: the start sequence\nstart'  # the stored passage stays as it is


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False])
async def test_the_order_of_the_search_stays_without_a_reranker(pictures, monkeypatch, enabled):
    from src.config import settings
    monkeypatch.setattr(settings, 'rerank_final_enabled', enabled)
    fit = MagicMock(side_effect=RuntimeError('no model'))
    order, _ = await pictures(SimpleNamespace(fit=fit))
    assert order == ['fonts', 'start', 'hub']
    assert fit.called == enabled


@pytest.mark.asyncio
@pytest.mark.parametrize('question,fits,shown', [
    ('Show me the hub diagram', [.002, .9, .3], ['b']),  # The others are listed, and can be opened there.
    ('List the hub diagrams', [.5, .002, .9], ['c', 'a']),
    ('Show me the hub diagram', [.002, .0001, .0015], ['a', 'c']),  # None fits well, so what comes closest.
    ('List the hub diagrams', [.7, .8, .9], ['c', 'b']),  # as many as the setting allows
    ('Explain the hub diagram', None, ['a', 'b']),  # An answer in words keeps the comparison it had.
    ('Show me the hub diagram', RuntimeError('no model'), ['a', 'b'])])
async def test_a_list_only_shows_the_pictures_that_fit(monkeypatch, question, fits, shown):
    from src.api import routes_ingest
    from src.config import settings
    from src.figures import service
    monkeypatch.setattr(settings, 'rerank_final_enabled', True)
    monkeypatch.setattr(settings, 'answer_images', 'auto')
    monkeypatch.setattr(settings, 'answer_max_images', 2)
    monkeypatch.setattr(service, 'authorized_figure', AsyncMock(side_effect=lambda doc, figure, *a: (None, {'figure_id': figure})))
    monkeypatch.setattr(service, 'reference', lambda doc, figure, relevance: {
        'filename': 'guide.pdf', 'figure_id': figure['figure_id'], 'caption': '', 'source_text': figure['figure_id'], 'description': ''})
    monkeypatch.setattr(service, '_best_fitting', AsyncMock(side_effect=lambda question, images: images))
    fit = MagicMock(side_effect=fits if isinstance(fits, Exception) else None, return_value=fits)
    monkeypatch.setattr(routes_ingest, 'get_vector_store', lambda: SimpleNamespace(fit=fit))
    images = await service.answer_images(question, [{'doc_id': 'd', 'figure_id': f} for f in 'abc'], ['team'], MagicMock())
    assert [i['figure_id'] for i in images] == shown
    assert fit.called == (fits is not None)


@pytest.mark.parametrize('question,expected', [
    ('list all diagrams', True), ('Show me the diagrams', True), ('what diagrams do you have?', True),
    ('Which pictures are available?', True), ('do we have any figures', True),
    ('please list all diagrams in my files', True), ('what diagrams are there in the documents?', True),
    ('list the diagrams for sdwan', False), ('show a Venn diagram', False),
    ('Which network diagrams are available?', False), ('show me the diagram of the hub', False), ('show me the diagram', False)])
def test_requests_for_every_diagram(question, expected):
    from src.figures.service import every_diagram_question
    assert every_diagram_question(question) == expected


@pytest.mark.asyncio
async def test_every_diagram_is_listed_by_file_and_page(monkeypatch):
    from src.agent import graph as graph_module, synthesizer
    from src.figures import service
    from src.retrieval import query_scope
    monkeypatch.setattr(query_scope, 'resolve_query_scope', AsyncMock(return_value=QueryScope(('d1', 'd2'), 'revision')))
    monkeypatch.setattr(graph_module, '_classify_node_factory', lambda registry: AsyncMock(side_effect=AssertionError('No model')))
    monkeypatch.setattr(synthesizer, 'generate', MagicMock(side_effect=AssertionError('No model')))
    monkeypatch.setattr(synthesizer, '_source_urls', lambda ids: {})
    monkeypatch.setattr(service, 'search_chunks', AsyncMock(side_effect=AssertionError('No search, which finds ten at most')))
    monkeypatch.setattr(service, 'reference', lambda doc, figure: {'available': True} if figure['figure_id'] != 'gone' else None)
    figures = [{'doc_id': 'd2', 'figure_id': 'map', 'page': 0, 'caption': 'Network map'},
               *({'doc_id': 'd1', 'figure_id': f'fig-{i}', 'page': i, 'caption': ''} for i in reversed(range(40))),
               {'doc_id': 'd1', 'figure_id': 'gone', 'page': 0}]
    docs = [SimpleNamespace(doc_id=d, filename=f, doc_type='pdf', acl_groups=['team']) for d, f in
            (('d1', 'branch guide.pdf'), ('d2', 'overview.vsdx'), ('d3', 'other team.pdf'))]
    store = SimpleNamespace(list_figures=AsyncMock(side_effect=lambda ids: [f for f in figures if f['doc_id'] in ids]),
                            list_documents=AsyncMock(return_value=docs))
    result = await create_agent_graph(MagicMock(), MagicMock(), store).ainvoke(
        {'question': 'list all diagrams', 'user_groups': ['team'], 'retrieved_chunks': []})
    assert result['answer'].startswith('Your files hold 41 stored figures:')
    assert [c.figure_id for c in result['citations']] == [*(f'fig-{i}' for i in range(40)), 'map']
    lines = result['answer'].splitlines()
    assert lines[2].startswith('- **branch guide.pdf**, page 1: fig-0 [E')
    assert lines[-1].startswith('- **overview.vsdx**, page 1: Network map [E')
    assert result['warnings'] == []


def test_a_diagram_list_that_does_not_fit_gives_the_total(monkeypatch):
    from src.agent import synthesizer
    from src.config import settings
    monkeypatch.setattr(synthesizer, '_source_urls', lambda ids: {})
    monkeypatch.setattr(settings, 'llm_max_context', 5000)
    chunks = [RetrievedChunk(text=f'Figure: f{i}', score=1., metadata=ChunkMetadata(
        doc_id='d1', filename='guide.pdf', doc_type='pdf', acl_groups=['team'], chunk_index=0, start_char=0,
        content_type='figure', figure_id=f'f{i}', page=i + 1)) for i in range(200)]
    result = synthesizer.diagram_listing_answer({'question': 'list all diagrams', 'retrieved_chunks': chunks,
                                                 'every_figure': True, 'figure_total': 200})
    listed = len(result['citations'])
    assert 10 < listed < 200 and result['warnings']
    assert result['answer'].startswith(f'Your files hold 200 stored figures. The first {listed} are listed, by file and page:')


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,question,expected', [
    ('auto', 'Explain SD-WAN for government to me', True),
    ('requested', 'Explain SD-WAN for government to me', False),
    ('off', 'Explain this SD-WAN diagram', False),
    ('requested', 'Explain this SD-WAN diagram', True),
])
async def test_normal_explanations_search_figures_according_to_policy(monkeypatch, mode, question, expected):
    from src.agent import graph as graph_module
    from src.agent.profiles import AnswerProfile
    from src.agent.strategies import graph_sources
    from src.figures import service
    from src.retrieval import query_scope
    scope = QueryScope(('d1',), 'revision')
    monkeypatch.setattr(query_scope, 'resolve_query_scope', AsyncMock(return_value=scope))
    monkeypatch.setattr(graph_module, '_classify_node_factory', lambda registry: AsyncMock(return_value={'query_type':QueryType.LOOKUP}))
    monkeypatch.setattr(graph_module, '_lookup_then_structured', AsyncMock(return_value={'retrieved_chunks':[]}))
    monkeypatch.setattr(graph_sources, 'retrieve_graph_sources', AsyncMock(return_value={}))
    chunk = RetrievedChunk(text='Government SD-WAN architecture', score=.9, metadata=ChunkMetadata(
        doc_id='d1', filename='sdwan.pdf', doc_type='pdf', acl_groups=['team'],
        chunk_index=1, start_char=0, content_type='figure', figure_id='p2-fig-001', page=2))
    search = AsyncMock(return_value=[chunk])
    monkeypatch.setattr(service, 'search_chunks', search)
    profile = {'config':AnswerProfile(name='Test', images=mode, graph_enrichment=False).model_dump()}
    graph = create_agent_graph(MagicMock(), MagicMock(), MagicMock(), include_synthesize=False)
    result = await graph.ainvoke({'question':question, 'user_groups':['team'], 'retrieved_chunks':[], 'answer_profile':profile})
    assert bool(search.await_count) == expected
    if expected:
        assert search.await_args.kwargs['allowed_doc_ids'] == ['d1']
        assert result['retrieved_chunks'][0].metadata.figure_id == 'p2-fig-001'


@pytest.mark.asyncio
@pytest.mark.parametrize('stored,shown', [(44, 0), (2, 2)])
async def test_a_list_of_every_diagram_does_not_pick_two_of_them(monkeypatch, stored, shown):
    """Comparing all of them with the question took most of the time, for two arbitrary pictures."""
    from src.config import settings
    from src.figures import service
    monkeypatch.setattr(settings, 'answer_images', 'auto')
    monkeypatch.setattr(settings, 'answer_max_images', 2)
    monkeypatch.setattr(service, 'authorized_figure', AsyncMock(side_effect=lambda d, f, *a: (SimpleNamespace(), {'figure_id': f})))
    monkeypatch.setattr(service, 'reference', lambda doc, figure, relevance=None: {'figure_id': figure['figure_id'], 'caption': ''})
    monkeypatch.setattr(service, '_best_fitting', AsyncMock(side_effect=lambda question, images: images))
    citations = [{'doc_id': 'd1', 'figure_id': f'f{i}', 'doc_type': 'pdf'} for i in range(stored)]
    images = await service.answer_images('list all diagrams', citations, ['team'], MagicMock())
    assert len(images) == shown
    assert len(await service.answer_images('explain the hub diagram', citations, ['team'], MagicMock())) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('question,noted', [('list all diagrams', False), ('explain the hub diagram', True)])
async def test_a_diagram_list_without_pictures_does_not_call_them_unavailable(monkeypatch, question, noted):
    from src.config import settings
    from src.figures import service
    from src.generation import rag_chain
    monkeypatch.setattr(settings, 'answer_images', 'auto')
    result = SimpleNamespace(citations=[SimpleNamespace(figure_id='f1')], images=[], warnings=[])
    monkeypatch.setattr(rag_chain, '_agent_query_streamed_bound', AsyncMock(return_value=result))
    monkeypatch.setattr(service, 'answer_images', AsyncMock(return_value=[]))
    await rag_chain.agent_query_streamed(question=question, user_groups=['team'], vector_store=MagicMock(),
                                         schema_registry=MagicMock(), metadata_store=MagicMock())
    assert bool(result.warnings) == noted
