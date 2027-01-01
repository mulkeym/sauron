from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from src.agent import synthesizer
from src.agent.profiles import AnswerProfile, snapshot
from src.agent.quote_support import unsupported_quotes, has_source_quote
from src.config import settings
from src.retrieval.models import Citation, ChunkMetadata, RetrievedChunk


def source():
    return Citation(doc_id='d', filename='topology.vsdx', doc_type='vsdx', chunk_index=0,
                    snippet='Shape 1: Azure storage', evidence_id='Ecanonical', relevance=1)


def test_mermaid_syntax_is_not_a_citation_or_verbatim_quotation():
    state = {'question': 'draw a diagram in mermaid', 'answer_profile': snapshot('test', 1, AnswerProfile(name='Test'))}
    pack = synthesizer.EvidencePack(citations=[source()], aliases={'E1': 'Ecanonical'})
    code = '```mermaid\nflowchart TD\n A[Endpoint]\n B["Storage components"]\n C[E1]\n```'
    result = synthesizer.finalize_answer(state, 'SAURON_STATUS: answer\nSupported components [E1].\n\n' + code,
                                         pack, aliases=pack.aliases)
    assert result['response_kind'] == 'answer'
    assert code in result['answer']
    assert '[Ecanonical]' in result['answer']
    assert not has_source_quote(code)
    assert unsupported_quotes('Run `erase all` [Ecanonical]', [source()])
    assert unsupported_quotes('"Invented label" [Ecanonical]', [source()])
    assert not synthesizer.finalize_answer(state, code, pack, aliases=pack.aliases)['citations']


@pytest.mark.parametrize('modern', [False, True])
def test_native_figures_match_saved_source_and_never_promote_ocr_or_generated_text(monkeypatch, modern):
    from src.api import routes_ingest
    native = 'Shape 1: Azure storage'
    record = dict(doc_id='d', figure_id='f', source='visio_page_render', analysis_status='source_extracted',
                  description=native, source_text=native if modern else '')
    store = SimpleNamespace(list_figures=AsyncMock(return_value=[record]))
    monkeypatch.setattr(routes_ingest, 'get_metadata_store', lambda: store)
    monkeypatch.setattr(synthesizer, '_source_urls', lambda ids: {})
    prefix = 'Figure: f\nCaption: page\nSource information:\n' if modern else 'Figure: f\nVisio page: page\nSource page ID: 1\n'
    def chunk(text, index=0, doc='d'):
        return RetrievedChunk(text='Document: topology.vsdx\nSummary: Invented overview\n\n' + text, score=1,
            metadata=ChunkMetadata(doc_id=doc, filename='topology.vsdx', doc_type='vsdx', chunk_index=index,
                start_char=0, acl_groups=['team'], content_type='figure', figure_id='f'))
    chunks = [chunk(prefix+native), chunk(prefix+'Unverified',1),
              chunk('Figure: f\nOCR text (recognition may contain errors):\n'+native,2),
              chunk(prefix+native,3,'denied')]
    pack = synthesizer.build_evidence_pack({'question':'summarize diagram', 'retrieved_chunks':chunks, 'allowed_doc_ids':['d']})
    assert [c.source_kind for c in pack.citations] == ['document','derived','derived']
    assert pack.citations[0].snippet == native
    assert not unsupported_quotes('"Azure storage" [' + pack.citations[0].evidence_id + ']', pack.citations)
    assert unsupported_quotes('"Invented overview" [' + pack.citations[0].evidence_id + ']', pack.citations)
    store.list_figures.assert_awaited_once_with(['d'])


def test_missing_native_records_fail_closed(monkeypatch):
    from src.api import routes_ingest
    store = SimpleNamespace(list_figures=AsyncMock(side_effect=RuntimeError('unavailable')))
    monkeypatch.setattr(routes_ingest, 'get_metadata_store', lambda: store)
    c=RetrievedChunk(text='Shape 1: label', score=1, metadata=ChunkMetadata(doc_id='d',filename='test.vsdx',
        doc_type='vsdx',chunk_index=0,start_char=0,acl_groups=['team'],content_type='figure',figure_id='f'))
    assert synthesizer.native_figure_passages([c]) == {}


def test_component_view_uses_native_labels_without_inventing_connections():
    from src.agent.diagram_answers import native_mermaid_answer
    state = {'question': 'draw this diagram in mermaid format',
             'answer_profile': snapshot('test', 1, AnswerProfile(name='Test'))}
    c = source().model_copy(update={'figure_id':'f', 'caption':'Logical view', 'page':1,
        'snippet':'Shape 1 () in group 9: Firewall\nShape 2 (): VPN GW\nShape 3 ()\nShape 4 (): "] --> BAD["'})
    pack = synthesizer.EvidencePack(citations=[c])
    r = native_mermaid_answer(state, pack)
    assert r['response_kind'] == 'answer'
    assert 'S1["Firewall"]' in r['answer']
    assert 'S2["VPN GW"]' in r['answer']
    assert 'S3[' not in r['answer']
    assert '-->' not in r['answer']
    assert 'partial view' in r['answer']
    assert native_mermaid_answer({**state,'question':'show exact connections in mermaid'}, pack) is None
    assert native_mermaid_answer(state, synthesizer.EvidencePack(citations=[c.model_copy(update={'source_kind':'derived'})])) is None
    assert native_mermaid_answer({**state,'answer_profile':snapshot('strict',1,AnswerProfile(name='Strict',insufficient_evidence='abstain'))}, pack) is None


def test_cited_filename_and_question_punctuation_are_not_failed_source_quotes():
    c=source()
    assert not unsupported_quotes('In `topology.vsdx` [Ecanonical]', [c])
    assert unsupported_quotes('In `different.vsdx` [Ecanonical]', [c])
    assert not unsupported_quotes('Regarding "summarize the diagram."', [c], 'summarize the diagram')
    assert unsupported_quotes('"Azure storage," [Ecanonical]', [c])


def test_quote_comma_repair_requires_exact_cited_words():
    from src.agent.quote_support import repair_quotation_punctuation
    c=source()
    assert repair_quotation_punctuation('"Azure storage," [Ecanonical]',[c]) == '"Azure storage", [Ecanonical]'
    for answer in ['"azure storage," [Ecanonical]', '"Azure storage," [Ewrong]',
                   '`Azure storage,` [Ecanonical]', '"Azure storage 9," [Ecanonical]']:
        assert repair_quotation_punctuation(answer,[c]) == answer
    code='```mermaid\nA["Azure storage,"]\n```\n[Ecanonical]'
    assert repair_quotation_punctuation(code,[c]) == code


def test_diagram_summary_excludes_unrelated_graph_context(monkeypatch):
    c=RetrievedChunk(text='native',score=1,metadata=ChunkMetadata(doc_id='d',filename='diagram.vsdx',
        doc_type='vsdx',chunk_index=0,start_char=0,acl_groups=['team'],content_type='figure',figure_id='f'))
    graph=c.model_copy(update={'text':'unrelated network assertions','metadata':c.metadata.model_copy(update={
        'doc_id':'knowledge-graph','figure_id':'','content_type':'text'})})
    monkeypatch.setattr(synthesizer,'native_figure_passages',lambda chunks, **kw:{('d','f','native'):'Shape 1: Firewall'})
    monkeypatch.setattr(synthesizer,'_source_urls',lambda ids:{})
    pack=synthesizer.build_evidence_pack({'question':'summarize the diagram','retrieved_chunks':[c,graph]})
    assert 'unrelated network assertions' not in pack.context
    assert [x.doc_id for x in pack.citations] == ['d']


def test_mermaid_output_format_is_not_a_retrieval_topic():
    from src.agent.strategies.technical import retrieval_subject, retrieval_question
    original='draw me the zero trust diagram in mermaid format'
    assert retrieval_subject(original) == 'the zero trust diagram'
    assert retrieval_question({'question':original}) == 'the zero trust diagram'
    assert retrieval_subject('summarize the zero trust diagram') == 'summarize the zero trust diagram'
    assert retrieval_subject('show Mermaid syntax examples') == 'Mermaid syntax examples'


def test_mermaid_does_not_choose_template_resource_page_over_architecture():
    from src.agent.diagram_answers import native_mermaid_answer
    state={'question':'draw zero trust in mermaid format','answer_profile':snapshot('test',1,AnswerProfile(name='Test'))}
    original=source().model_copy(update={'figure_id':'architecture','caption':'Spoke VNets','snippet':'Shape 1 (): VM','relevance':.8})
    font=original.model_copy(update={'figure_id':'font','caption':'Resources: Updating Font','relevance':1.,'snippet':'Shape 2 (): Font'})
    r=native_mermaid_answer(state,synthesizer.EvidencePack(citations=[font,original]))
    assert 'Spoke VNets' in r['answer']
    assert 'Font' not in r['answer']


def test_complete_page_expansion_requires_a_verified_native_chunk(monkeypatch):
    from src.api import routes_ingest
    text='Shape 1 (): Firewall\nShape 2 (): VPN GW'
    store=SimpleNamespace(list_figures=AsyncMock(return_value=[{'doc_id':'d','figure_id':'f',
        'source':'visio_page_render','analysis_status':'source_extracted','description':text}]))
    monkeypatch.setattr(routes_ingest,'get_metadata_store',lambda:store)
    c=RetrievedChunk(text='Figure: f\nSource page ID: 1\nShape 1 (): Firewall',score=1,
        metadata=ChunkMetadata(doc_id='d',filename='test.vsdx',doc_type='vsdx',chunk_index=0,
            start_char=0,acl_groups=['team'],content_type='figure',figure_id='f'))
    assert list(synthesizer.native_figure_passages([c],complete=True).values()) == [text]
    bad=c.model_copy(update={'text':c.text.replace('Firewall','Forged')})
    assert synthesizer.native_figure_passages([bad],complete=True) == {}


def test_component_view_prefers_saved_group_labels_over_page_titles():
    from src.agent.diagram_answers import native_mermaid_answer
    state={'question':'draw in mermaid','answer_profile':snapshot('test',1,AnswerProfile(name='Test'))}
    c=source().model_copy(update={'figure_id':'f','snippet':'Shape 1 (): Heading\n'+ '\n'.join(
        f'Shape {i+2} () in group 9: {label}' for i,label in enumerate(['Firewall','VPN GW','User','Admin','Firewall']))})
    r=native_mermaid_answer(state,synthesizer.EvidencePack(citations=[c]))
    assert 'Heading' not in r['answer']
    assert r['answer'].count('["Firewall"]') == 1
    assert '["VPN GW"]' in r['answer']


def found(doc, text, score, figure='', file_type='pdf', caption=''):
    return RetrievedChunk(text=text, score=score, metadata=ChunkMetadata(
        doc_id=doc, filename=f'{doc}.{file_type}', doc_type=file_type, chunk_index=0, start_char=0, acl_groups=['team'],
        content_type='figure' if figure else 'text', figure_id=figure, caption=caption))


@pytest.fixture
def mixed(monkeypatch):
    """A Visio page that hardly fits, and a PDF, a slide and a guide that fit well."""
    monkeypatch.setattr(synthesizer, 'native_figure_passages', lambda chunks, **kw: {
        (c.metadata.doc_id, c.metadata.figure_id, c.text): 'Shape 1 (): Font\nShape 2 (): Logo'
        for c in chunks if c.metadata.doc_type == 'vsdx' and c.metadata.figure_id})
    monkeypatch.setattr(synthesizer, '_source_urls', lambda ids: {})
    return [found('drawing', 'Shape 1 (): Font', .1, 'page-10', 'vsdx', 'Resources'),
            found('manual', 'The start sequence has ten steps.', .9),
            found('manual', 'Figure: start sequence, drawn as ten boxes', .8, 'p82', caption='Start sequence'),
            found('slides', 'Figure: sensor to gateway', .7, 's1', 'pptx'),
            found('guide', 'Figure: two routers and a hub', .6, 'fig-001', 'docx')]


@pytest.mark.parametrize('question', [
    'What does the diagram of the start sequence show?', 'Explain the start sequence with a diagram',
    'Draw the start sequence diagram in mermaid format', 'Draw the start sequence in mermaid'])
def test_a_question_about_a_diagram_gets_the_passages_of_every_kind_of_file(mixed, question):
    pack = synthesizer.build_evidence_pack({'question': question, 'retrieved_chunks': mixed})
    assert {(c.doc_id, c.figure_id) for c in pack.citations} == {
        ('drawing', 'page-10'), ('manual', ''), ('manual', 'p82'), ('slides', 's1'), ('guide', 'fig-001')}


def test_a_list_of_diagrams_keeps_the_order_of_the_search_and_every_kind_of_file(mixed):
    order = [mixed[2], mixed[0], mixed[4], mixed[3]]
    result = synthesizer.diagram_listing_answer({
        'question': 'Show me the start sequence diagram', 'retrieved_chunks': order, 'diagram_discovery': True, 'figure_total': 46})
    assert [c.figure_id for c in result['citations']] == ['p82', 'page-10', 'fig-001', 's1']
    assert result['answer'].startswith('These are the 4 stored figures that fit your request best, of 46 in your files, best match first.')
    assert [line.split('**')[1] for line in result['answer'].splitlines() if line.startswith('- ')] == [
        'manual.pdf', 'drawing.vsdx', 'guide.docx', 'slides.pptx']


def test_the_component_view_is_only_drawn_when_a_visio_file_fits_best(mixed):
    from src.agent.diagram_answers import native_mermaid_answer
    state = {'question': 'Draw the start sequence in mermaid', 'answer_profile': snapshot('test', 1, AnswerProfile(name='Test'))}
    def view(chunks):
        return native_mermaid_answer(state, synthesizer.build_evidence_pack({**state, 'retrieved_chunks': chunks}))
    drawing, text, picture, *_ = mixed
    assert view([drawing, text]) is None
    assert view([drawing, picture]) is None
    # Text of the same Visio file may fit better than its page.
    assert 'Font' in view([drawing, found('drawing', 'Fonts and logos', .9, file_type='vsdx'), found('manual', 'Start', .05)])['answer']
    # Table rows, neighbours and notes have scores of their own.
    table = found('manual', 'a row', 5.).model_copy(update={'original': 'Port | Speed'})
    beside = found('manual', 'next page', 5.).model_copy(update={'beside': True})
    assert 'Font' in view([drawing, table, beside, found('map-reduce', 'notes', 5.)])['answer']


class Drawings:
    """Stored pictures, and the scores that the search and the reranker give them."""

    def __init__(self, monkeypatch):
        self.monkeypatch, self.records, self.chunks, self.searched, self.asked = monkeypatch, [], [], [], []
        self.fits, self.text, self.recovered = {}, [], {}

    def add(self, name, caption, labels, fit, score=.5, doc='drawing', file_type='vsdx', pieces=1):
        body = '\n\n'.join(f'Shape {n} (): {label}' for n, label in enumerate(labels, 1))
        native = file_type == 'vsdx'
        self.records.append({'doc_id': doc, 'figure_id': name, 'caption': caption, 'description': body, 'source_text': '',
                             **({'source': 'visio_page_render', 'analysis_status': 'source_extracted'} if native else {'source': 'embedded'})})
        self.fits[labels[0]] = fit
        for n in range(pieces):
            head = f'Figure: {name}\nThis file is about the main hub.\nSource page ID: 1\n' if native else f'Figure: {name}\n'
            chunk = found(doc, head + body, score, name, file_type, caption)
            self.chunks.append(chunk.model_copy(update={'metadata': chunk.metadata.model_copy(update={'chunk_index': n})}))

    def fit(self, question, texts):
        self.asked.append((question, texts))
        scores = [next(fit for label, fit in self.fits.items() if label in text) for text in texts]
        return [score(question) if callable(score) else score for score in scores]

    async def ask(self, question, **state):
        """What the evidence and the drawing for a question are, from the search to the answer."""
        from src.agent import graph as graph_module
        from src.agent.diagram_answers import native_mermaid_answer
        from src.agent.state import QueryType
        from src.agent.strategies import graph_sources
        from src.api import routes_ingest
        from src.figures import service
        from src.retrieval import query_scope, stored_tables
        patch = self.monkeypatch.setattr

        async def search(query, groups, vectors, records, top_k=5, **scope):
            self.searched.append((query, top_k, scope.get('allowed_doc_ids')))
            return self.chunks[:top_k]
        store = SimpleNamespace(list_figures=AsyncMock(side_effect=lambda ids: [r for r in self.records if r['doc_id'] in ids]))
        patch(service, 'search_chunks', search)
        patch(routes_ingest, 'get_metadata_store', lambda: store)
        patch(synthesizer, '_source_urls', lambda ids: {})
        patch(query_scope, 'resolve_query_scope', AsyncMock(return_value=query_scope.QueryScope(('drawing', 'manual'), 'revision')))
        patch(graph_module, '_classify_node_factory', lambda registry: AsyncMock(return_value={'query_type': QueryType.LOOKUP}))
        patch(graph_module, '_search_text_and_tables', AsyncMock(return_value={'retrieved_chunks': self.text}))
        patch(stored_tables, 'find_tables', AsyncMock(return_value=None))
        patch(graph_sources, 'retrieve_graph_sources', AsyncMock(return_value=self.recovered))
        vectors = SimpleNamespace(fit=self.fit, rerank_chunks=lambda *a, **k: None, neighbours=lambda chunks: [])
        app = graph_module.create_agent_graph(vectors, None, store, include_synthesize=False)
        result = await app.ainvoke({'question': question, 'user_groups': ['team'], 'retrieved_chunks': [],
                                    'answer_profile': snapshot('test', 1, AnswerProfile(name='Test')), **state})
        self.leading = result.get('technical_context_keys')
        pack = synthesizer.build_evidence_pack(result)
        answer = native_mermaid_answer(result, pack)
        return pack, answer and answer['citations'][0].caption


@pytest.fixture
def drawings(monkeypatch):
    """A Visio file whose summary, which every passage repeats, makes the search prefer the wrong page."""
    monkeypatch.setattr(settings, 'rerank_final_enabled', True)
    made = Drawings(monkeypatch)
    made.add('page-1', 'Remote sites', ['Branch'], .03, score=1.2)
    made.add('page-2', 'Main hub', ['Firewall'], .99, score=.01)
    made.add('page-3', 'Storage', ['Backup'], .0, score=1.1)
    return made


@pytest.mark.asyncio
async def test_the_page_that_fits_by_its_own_words_is_drawn(drawings):
    # More than ten passages of another file fit better, so the page would be left out by its score.
    drawings.text = [
        RetrievedChunk(text=f'Hub {n}', score=1.4, metadata=ChunkMetadata(doc_id='manual', filename='manual.pdf', doc_type='pdf',
                       chunk_index=n, start_char=0, acl_groups=['team'])) for n in range(13)]
    pack, drawn = await drawings.ask('Draw the main hub diagram in mermaid format')
    assert drawn == 'Main hub'
    assert pack.citations[0].figure_id == 'page-2'
    assert drawings.searched == [('the main hub diagram', 20, ['drawing', 'manual'])]
    [(question, texts)] = drawings.asked
    assert question == 'the main hub diagram'
    assert texts[1] == 'drawing.vsdx\nMain hub\nShape 1 (): Firewall', 'without the summary that all pages repeat'


@pytest.mark.asyncio
async def test_a_picture_of_another_file_can_be_what_is_to_be_drawn(drawings):
    """A PDF picture has no labels of its own to draw, so the model answers, with that picture among its sources."""
    drawings.add('p7-fig-001', 'Figure 3: Start sequence', ['Ten boxes in a row'], .995, doc='manual', file_type='pdf', score=.01)
    pack, drawn = await drawings.ask('Draw the start sequence in mermaid')
    assert drawn is None
    assert 'p7-fig-001' in {c.figure_id for c in pack.citations}


@pytest.mark.asyncio
async def test_no_page_is_drawn_when_none_clearly_fits(drawings):
    drawings.fits.update(Firewall=.04)
    pack, drawn = await drawings.ask('Draw how backups are protected in mermaid')
    assert drawn is None
    assert {c.figure_id for c in pack.citations} == {'page-1', 'page-2', 'page-3'}, 'the model can still use them'


@pytest.mark.asyncio
@pytest.mark.parametrize('question, title', [
    ('Draw the remote sites in mermaid', 'Remote sites'),
    ('Draw the remote sites with cloud services in mermaid', 'Remote sites with cloud services'),
    ('Draw the network of the branches in mermaid', 'Remote sites with cloud services')])
async def test_of_pages_that_fit_about_equally_the_one_named_is_drawn(drawings, question, title):
    drawings.add('page-4', 'Remote sites with cloud services', ['Cloud'], .996)
    drawings.fits.update(Branch=.995, Firewall=.0)
    assert (await drawings.ask(question))[1] == title


@pytest.mark.asyncio
async def test_a_title_in_the_question_does_not_outdo_a_page_that_fits_far_better(drawings):
    drawings.fits.update(Backup=.2)
    assert (await drawings.ask('Draw the main hubs with their storage in mermaid'))[1] == 'Main hub'


@pytest.mark.asyncio
async def test_a_follow_up_is_understood_with_the_earlier_questions(drawings):
    earlier = [{'role': 'user', 'content': 'Which page shows the main hub?'}, {'role': 'assistant', 'content': 'The second one.'}]
    drawings.fits.update(Firewall=lambda question: .3 if 'main hub' in question else .01)
    assert (await drawings.ask('draw this diagram in mermaid', conversation=earlier))[1] == 'Main hub'
    # A question that says it all isn't blurred by an earlier one about something else.
    drawings.fits.update(Backup=lambda question: .9 if 'main hub' not in question else .02, Firewall=.4)
    assert (await drawings.ask('draw the backups in mermaid', conversation=earlier))[1] == 'Storage'


@pytest.mark.asyncio
@pytest.mark.parametrize('question', ['draw this diagram in mermaid format', 'Now draw it in mermaid', 'please draw that page as mermaid'])
async def test_words_that_only_point_at_something_are_not_compared(drawings, question):
    """Alone they fit some picture by chance."""
    drawings.fits.update(Backup=lambda asked: .02 if 'main hub' in asked else .5, Firewall=lambda asked: .3 if 'main hub' in asked else .01)
    earlier = [{'role': 'user', 'content': 'Which page shows the main hub?'}, {'role': 'assistant', 'content': 'The second one.'}]
    assert (await drawings.ask(question, conversation=earlier))[1] == 'Main hub'
    assert (await drawings.ask(question))[1] == 'Storage', 'there is nothing else to go by'


@pytest.mark.asyncio
async def test_the_page_leads_the_passages_that_had_to_stay_already(drawings):
    drawings.recovered = {'retrieved_chunks': [], 'technical_context_keys': ['a passage']}
    await drawings.ask('Draw the main hub in mermaid')
    assert len(drawings.leading) == 2 and 'page-2' in drawings.leading[0] and drawings.leading[1] == 'a passage'


@pytest.mark.asyncio
@pytest.mark.parametrize('question, title', [('Draw the network in mermaid', 'Main hub'), ('Draw the fonts page in mermaid', 'Resources: Fonts')])
async def test_a_page_of_drawing_instructions_is_only_drawn_on_request(drawings, question, title):
    drawings.add('page-5', 'Resources: Fonts', ['Pick a font'], .999)
    assert (await drawings.ask(question))[1] == title


@pytest.mark.asyncio
async def test_the_five_pictures_that_fit_best_are_given_with_all_their_passages(drawings):
    for n in range(4, 9):
        drawings.add(f'page-{n}', f'Site {n}', [f'Label-{n}'], n / 10, file_type='pdf', doc='manual', pieces=2)
    pack, _ = await drawings.ask('Draw the main hub in mermaid')
    assert sorted(c.figure_id for c in pack.citations) == ['page-2'] + [f'page-{n}' for n in (5, 6, 7, 8) for _ in range(2)]


@pytest.mark.asyncio
async def test_a_drawing_is_searched_for_even_if_answers_show_no_pictures(drawings, monkeypatch):
    monkeypatch.setattr(settings, 'answer_images', 'off')
    assert (await drawings.ask('Draw the main hub in mermaid'))[1] == 'Main hub'


@pytest.mark.asyncio
@pytest.mark.parametrize('broken', [False, True])
async def test_without_the_reranker_the_score_of_the_search_decides(drawings, monkeypatch, broken):
    if broken:
        monkeypatch.setattr(drawings, 'fit', lambda *a: 1 / 0)
    else:
        monkeypatch.setattr(settings, 'rerank_final_enabled', False)
    assert (await drawings.ask('Draw the main hub in mermaid'))[1] == 'Remote sites'


@pytest.mark.parametrize('question, subject', [
    ('mermaid diagram of the storage network', 'the storage network'),
    ('Can you draw the main hub as a mermaid diagram?', 'the main hub'),
    ('give me a mermaid drawing of the main hub', 'the main hub')])
def test_the_wish_for_a_drawing_is_not_part_of_what_is_searched(question, subject):
    from src.agent.strategies.technical import retrieval_subject
    assert retrieval_subject(question) == subject
