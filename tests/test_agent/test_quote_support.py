from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.profiles import AnswerProfile, snapshot
from src.agent.quote_support import retrieve_quote_support, unsupported_quotes, needs_quoted_support
from src.agent.synthesizer import EvidencePack, finalize_answer, synthesize_answer
from src.retrieval.models import Citation, ChunkMetadata, RetrievedChunk


def citation(eid='Etext', text='If the status is not READY within 90 seconds, restore the configuration.', **kw):
    return Citation(evidence_id=eid, doc_id='doc', filename='guide.pdf', doc_type='pdf',
                    chunk_index=1, snippet=text, relevance=1, **kw)


def test_quote_must_match_its_own_primary_citation_not_another_source():
    source = citation()
    figure = citation('Efigure', 'A screen with a timeline.', source_kind='derived')
    body = '"If the status is not READY within 90 seconds" [Efigure].'
    assert unsupported_quotes(body, [source, figure])
    assert not unsupported_quotes(body.replace('Efigure', 'Etext'), [source, figure])
    assert unsupported_quotes(body.replace('Efigure', 'Etext').replace('not READY', 'READY'), [source])
    assert unsupported_quotes(body.replace('Efigure', 'Etext').replace('90', '60'), [source])
    assert unsupported_quotes('"Jade-B to Jade-A" [Etext]', [citation(text='Jade-A to Jade-B')])


def test_quote_normalizes_pdf_layout_but_not_case_or_generated_summaries():
    source = citation(text='IfthestatusisnotREADYwithin90seconds,restoretheconfiguration.')
    assert not unsupported_quotes('“If the status is not READY\nwithin 90 seconds” [Etext]', [source])
    assert unsupported_quotes('"If the status is not ready within 90 seconds" [Etext]', [source])
    assert unsupported_quotes('"not READY within 9 0 seconds" [Etext]', [source])
    generated = citation(text='Document: guide.pdf\nSummary: A secure federal network.\n\nOriginal unrelated text.')
    assert unsupported_quotes('"A secure federal network" [Etext]', [generated])
    assert not unsupported_quotes('The "special" feature is documented [Etext].', [source], 'what is special?')


def test_failed_quote_returns_no_claim_or_citation_and_repair_cannot_drop_quotes():
    p = EvidencePack(citations=[citation()])
    result = finalize_answer({}, 'The answer is "READY within 60 seconds" [Etext].', p)
    assert result['validation_reason'] == 'unsupported_quote'
    assert not result['citations'] and '60 seconds' not in result['answer']
    assert finalize_answer({}, 'Restore within 60 seconds [Etext].', p,
                           require_quotes=True)['validation_reason'] == 'unsupported_quote'


def test_direction_and_procedures_need_original_quoted_support():
    assert needs_quoted_support({'question': 'What do the two lines represent?'})
    assert needs_quoted_support({'question': 'How do I configure this?', 'technical_intent': 'procedure'})
    assert not needs_quoted_support({'question': 'What is special about this product?'})


def test_quote_retrieval_checks_current_acl_dataset_and_revision(monkeypatch):
    from src.api import routes_ingest
    source = citation()
    p = EvidencePack(citations=[source])
    failures = [{'quote': 'not READY within 90 seconds', 'evidence_ids': ['Etext']}]
    state = {'question': 'when to restore?', 'user_groups': ['team'], 'allowed_doc_ids': ['doc'],
             'dataset_ids': [1], 'edition_decisions': {'doc': {'source_revision': 'saved'}}}
    meta = SimpleNamespace(content_hash='saved', acl_groups=['team'], dataset_id=1)
    store = SimpleNamespace(get_document=AsyncMock(return_value=meta))
    vs = MagicMock()
    chunk = RetrievedChunk(text=source.snippet, score=.5, metadata=ChunkMetadata(
        doc_id='doc', filename='guide.pdf', doc_type='pdf', chunk_index=1, start_char=0, acl_groups=['team']))
    vs.read_document_page.return_value = ([chunk], False)
    monkeypatch.setattr(routes_ingest, 'get_metadata_store', lambda: store)
    monkeypatch.setattr(routes_ingest, 'get_vector_store', lambda: vs)
    repaired = retrieve_quote_support(state, p, failures)
    assert repaired['retrieved_chunks'][0].text == source.snippet
    assert repaired['edition_decisions'] == state['edition_decisions']
    vs.read_document_page.assert_called_once_with('doc', ['team'], limit=256)
    for overrides in ({'content_hash': 'changed'}, {'acl_groups': ['other']}, {'dataset_id': 2}):
        vs.reset_mock()
        store.get_document.return_value = SimpleNamespace(**{**vars(meta), **overrides})
        assert retrieve_quote_support(state, p, failures) is None
        vs.read_document_page.assert_not_called()
    assert retrieve_quote_support({**state, 'allowed_doc_ids': []}, p, failures) is None


@pytest.mark.parametrize('changes, found', [
    ({}, True), ({'allowed_doc_ids': ['other']}, False), ({'user_groups': ['strangers']}, False), ({'dataset_ids': [2]}, False),
])
def test_a_quotation_from_the_knowledge_graph_is_looked_up_in_its_document(monkeypatch, changes, found):
    from src.api import routes_ingest
    graph = Citation(evidence_id='Egraph', doc_id='knowledge-graph', filename='knowledge_graph', doc_type='graph', chunk_index=0, relevance=.5, source_kind='derived',
                     snippet='Knowledge Graph Context:\nDerived graph relationship [map.pdf]: READY: A status.\nSource excerpt [other.pdf]: Nothing.\n'
                             'Source excerpt [guide.pdf]: Before that,\n' + citation().snippet)
    docs = [SimpleNamespace(doc_id=i, filename=f'{n}.pdf', content_hash='saved', acl_groups=['team'], dataset_id=1)
            for i, n in (('doc', 'guide'), ('other', 'other'), ('map', 'map'))]
    async def usable(groups=None):
        return [d for d in docs if set(groups) & set(d.acl_groups)]
    store = SimpleNamespace(get_document=AsyncMock(side_effect=lambda i: next(d for d in docs if d.doc_id == i)), list_documents=usable)
    vs = MagicMock()
    vs.read_document_page.return_value = ([RetrievedChunk(text=citation().snippet, score=.5, metadata=ChunkMetadata(
        doc_id='doc', filename='guide.pdf', doc_type='pdf', chunk_index=1, start_char=0, acl_groups=['team']))], False)
    monkeypatch.setattr(routes_ingest, 'get_metadata_store', lambda: store)
    monkeypatch.setattr(routes_ingest, 'get_vector_store', lambda: vs)
    state = {'question': 'when to restore?', 'user_groups': ['team'], 'allowed_doc_ids': ['doc', 'other', 'map'], 'dataset_ids': [1],
             'edition_decisions': {i: {'source_revision': 'saved'} for i in ('doc', 'other', 'map')}, **changes}
    repaired = retrieve_quote_support(state, EvidencePack(citations=[graph]), [{'quote': 'not READY within 90 seconds', 'evidence_ids': ['Egraph']}])
    assert [c.args[0] for c in vs.read_document_page.call_args_list] == (['doc'] if found else [])
    assert bool(repaired) == found and (not found or repaired['retrieved_chunks'][0].metadata.doc_id == 'doc')


def test_quote_repair_regenerates_against_new_evidence_never_relabels_old_answer(monkeypatch):
    from src.agent import synthesizer, quote_support
    state = {'question': 'when to restore?', 'answer_profile': snapshot('test', 1, AnswerProfile(name='test'))}
    old = EvidencePack(context='old', model_context='[E1] A screen.',
        citations=[citation('Efigure', 'A screen.', source_kind='derived')], aliases={'E1': 'Efigure'})
    new = EvidencePack(context='new', model_context='[E1] ' + citation().snippet,
        citations=[citation()], aliases={'E1': 'Etext'})
    monkeypatch.setattr(synthesizer, 'build_evidence_pack', MagicMock(side_effect=[old, new]))
    monkeypatch.setattr(quote_support, 'retrieve_quote_support', lambda *a: {**state, 'repaired': True})
    generator = MagicMock(side_effect=[
        'SAURON_STATUS: answer\n"not READY within 90 seconds" [E1].',
        'SAURON_STATUS: answer\n"If the status is not READY within 90 seconds" [E1].'])
    monkeypatch.setattr(synthesizer, 'generate', generator)
    result = synthesize_answer(state)
    assert result['response_kind'] == 'answer'
    assert [c.evidence_id for c in result['citations']] == ['Etext']
    assert generator.call_count == 2
    assert generator.call_args_list[0].kwargs['user_prompt'] != generator.call_args_list[1].kwargs['user_prompt']
    assert 'A screen.' not in generator.call_args_list[1].kwargs['user_prompt']


def test_inline_commands_need_literal_original_support_even_if_user_supplies_them():
    source = citation(text='Run show system status to check FIPS.')
    assert not unsupported_quotes('Run `show system status` [Etext].', [source])
    assert unsupported_quotes('Run `show certificate signing-request decoded` [Etext].', [source])
    assert unsupported_quotes('Run `show bogus` [Etext].', [source], 'Can I run show bogus?')


@pytest.mark.parametrize('policy', ['partial', 'abstain'])
@pytest.mark.parametrize('clarification', ['when_needed', 'answer_with_caveats'])
@pytest.mark.parametrize('fields', [[], ['software_version']])
@pytest.mark.parametrize('repair_kind', ['format', 'quotation'])
def test_repair_keeps_selected_policy_and_clarification_contract(policy, clarification, fields, repair_kind):
    from src.agent.synthesizer import get_system_prompt, FORMAT_REPAIR, QUOTE_REPAIR
    profile = AnswerProfile(name='test', insufficient_evidence=policy,
                            clarification=clarification, clarification_fields=fields)
    prompt = get_system_prompt(snapshot('test', 1, profile), technical_intent='procedure',
                               repair=FORMAT_REPAIR if repair_kind == 'format' else QUOTE_REPAIR)
    assert prompt.count('Response format') == 1
    assert ('Answer the supported part' in prompt) == (policy == 'partial')
    assert ('Answer only if evidence supports the complete requested answer' in prompt) == (policy == 'abstain')
    assert ('SAURON_STATUS: clarification' in prompt) == (clarification == 'when_needed' and bool(fields))
    assert 'If no supported quotation answers the question' not in prompt
    assert 'include quoted original support' in prompt


@pytest.mark.parametrize("intent, expected", [("", "answer"), ("procedure", "insufficient_evidence"), ("command_reference", "insufficient_evidence")])
def test_repair_preserves_original_quoted_support_requirement(monkeypatch, intent, expected):
    from src.agent import synthesizer, quote_support
    state = {'question': 'What is documented?', 'technical_intent': intent, 'answer_profile': snapshot('test', 1, AnswerProfile(name='test'))}
    evidence = EvidencePack(context='source', citations=[citation()], aliases={'E1': 'Etext'})
    monkeypatch.setattr(synthesizer, 'build_evidence_pack', lambda _: evidence)
    monkeypatch.setattr(quote_support, 'retrieve_quote_support', lambda *args: None)
    generator = MagicMock(side_effect=['SAURON_STATUS: answer\n"READY within 60 seconds" [E1].',
                                      'SAURON_STATUS: answer\nRestore if readiness fails within 90 seconds [E1].'])
    monkeypatch.setattr(synthesizer, 'generate', generator)
    assert synthesize_answer(state)['response_kind'] == expected
    assert generator.call_count == 2


def test_verified_inline_literals_count_as_original_support():
    from src.agent.quote_support import has_source_quote
    source = citation(text='The filename follows the format date-time-admin-tech.tar.gz.')
    answer = 'The output is `date-time-admin-tech.tar.gz` [Etext].'
    assert has_source_quote(answer, citations=[source])
    assert finalize_answer({}, answer, EvidencePack(citations=[source]), require_quotes=True)['response_kind'] == 'answer'
    for invalid in ['The file is `invented.tar.gz` [Etext].', 'Open `guide.pdf` [Etext].',
                    '`date-time-admin-tech.tar.gz` [Eother].', '```text\ndate-time-admin-tech.tar.gz\n```\n[Etext]']:
        assert not has_source_quote(invalid, citations=[source])
    generated = citation(text=source.snippet, source_kind='derived')
    assert not has_source_quote(answer, citations=[generated])


def plain(answer, *supplied, question='explain zero trust', **kw):
    """The checked answer, given the passages supplied to the model."""
    return finalize_answer({'question': question}, answer, EvidencePack(citations=list(supplied)), **kw)


@pytest.mark.parametrize('answer, shown', [
    # Capital letters and punctuation differ from the passage.
    ('It is a "Never trust, always verify" model [Etext].', 'It is a Never trust, always verify model [Etext].'),
    ('It means \u201cnever trust always verify.\u201d [Etext]', 'It means never trust always verify. [Etext]'),
    # The name of a file or a heading.
    ('See "Example zero trust" [Etext].', 'See Example zero trust [Etext].'),
    ('See "Access Principles" [Etext].', 'See Access Principles [Etext].'),
    # The page of a source.
    ('It is on "page 5" [Etext].', 'It is on page 5 [Etext].'),
    # Wording from the summary Sauron wrote for the cited document.
    ('It shows "a design with three zones" [Etext].', 'It shows a design with three zones [Etext].'),
    # A term from the question, or a short label that another supplied passage uses.
    ('This is "Zero Trust" [Etext].', 'This is Zero Trust [Etext].'),
    ('Traffic enters the "Branch Zone" [Etext].', 'Traffic enters the Branch Zone [Etext].'),
])
def test_wording_that_is_not_an_exact_quotation_loses_its_quotation_marks(answer, shown):
    source = citation(text='Document: Example Zero Trust.pdf\nSummary: A design with three zones.\n\n'
                           'The design says never trust, always verify.', section_title='Access principles', page=5)
    source.filename = 'Example Zero Trust.pdf'
    other = citation('Eother', 'Shapes: Branch Zone, Data Centre Zone')
    result = plain(answer, source, other)
    assert result['response_kind'] == 'answer'
    assert result['answer'] == shown


def test_an_exact_quotation_keeps_its_quotation_marks():
    source = citation(text='The design says never trust, always verify.')
    answer = 'The rule is "never trust, always verify" [Etext].'
    assert plain(answer, source)['answer'] == answer


@pytest.mark.parametrize('answer', [
    'Restore within "60 seconds" [Etext].',                         # another number
    'Set the limit to "9 0 seconds" [Etext].',                      # digits that are not one number
    'The level is "5 DBM" [Etext].',                                # lost its minus sign
    'Traffic goes "Jade-B to Jade-A" [Etext].',                     # the other direction
    'It says "always trust, never verify" [Etext].',                # another meaning
    'It says "every branch must use two tunnels" [Etext].',         # a sentence from a document it doesn't cite
    'Run `Show System Status` [Etext].',                            # a command must match exactly
    'It is on "page 6" [Etext].',                                   # no source is from that page
    'It says "a summary of another file" [Etext].',                 # the summary of a file it doesn't cite
    'See `p5-fig-002` [Etext].',                                    # no source has that picture
])
def test_other_words_numbers_directions_and_commands_are_still_rejected(answer):
    source = citation(text='Never trust, always verify. Wait 90 seconds. Jade-A to Jade-B is -5 dBm. Run show system status.')
    source.page = 5
    other = citation('Eother', 'Document: other.pdf\nSummary: A summary of another file.\n\nEvery branch must use two tunnels.')
    other.doc_id = 'doc-2'
    assert plain(answer, source, other)['validation_reason'] == 'unsupported_quote'


def test_a_sentence_from_another_passage_of_the_document_gets_its_words_and_citation():
    source, other = citation(text='Never trust, always verify.'), citation('Eother', 'Every branch must use two tunnels.')
    assert plain('It says "every branch must use two tunnels" [Etext].', source, other)['answer'] == (
        'It says "Every branch must use two tunnels." [Eother] [Etext].')


def test_the_name_of_a_cited_picture_is_not_a_quotation():
    source = citation(text='Branch Zone', figure_id='p5-fig-001')
    answer = 'The zones are in `p5-fig-001` [Etext].'
    assert plain(answer, source)['answer'] == answer


def test_a_procedure_still_needs_an_exact_quotation():
    source = citation(text='Restore the configuration after 90 seconds.')
    answer = 'First "RESTORE the configuration" [Etext].'
    assert plain(answer, source, require_quotes=True)['validation_reason'] == 'unsupported_quote'
    assert plain(answer, source)['response_kind'] == 'answer'


def test_marks_are_dropped_next_to_inline_code_and_never_inside_it():
    source = citation(text='Run show system status to list the Edge Routers. The option is name="Core".')
    answer = 'Run `show system status` for the "edge routers", with `name="Core"` [Etext].'
    assert plain(answer, source)['answer'] == 'Run `show system status` for the edge routers, with `name="Core"` [Etext].'


@pytest.mark.parametrize('answer, accepted', [
    # The line above a list names the source for the whole list.
    ('The diagram shows [Etext]:\n\n- "Branch Zone holds the edge routers"\n\n- "HTTPS only"', True),
    ('**As drawn:** [Etext]\n\n1. "HTTPS only"', True),
    ('The diagram shows [Etext]:\n\n- "Branch Zone holds the core routers"', False),
    # This list isn't introduced by the line above it, and this isn't a list.
    ('The diagram is large [Etext].\n\n- `HTTPS only`', False),
    ('The diagram shows [Etext]:\n\nThere is `HTTPS only`.', False),
])
def test_a_list_can_take_its_source_from_the_line_that_introduces_it(answer, accepted):
    source = citation(text='Branch Zone holds the edge routers. HTTPS only.')
    result = plain(answer, source)
    assert (result['response_kind'] == 'answer') is accepted
    if accepted:
        assert result['answer'] == answer


SENTENCE = 'Every branch must use two tunnels.'


@pytest.mark.parametrize('required', [False, True])
def test_a_quotation_credited_to_the_wrong_passage_also_gets_the_right_one(required):
    source = citation(text='Branches connect to the hub.', page=3)
    far, near = citation('Efar', SENTENCE, page=9), citation('Enear', SENTENCE, page=4)
    result = plain('It says "Every branch must use two tunnels" [Etext].', source, far, near, require_quotes=required)
    assert result['answer'] == 'It says "Every branch must use two tunnels" [Enear] [Etext].'
    assert [c.evidence_id for c in result['citations']] == ['Etext', 'Enear']


@pytest.mark.parametrize('ending, shown', [('".', '" [Eother].'), (',"', '" [Eother],'), ('."', '" [Eother].')])
def test_a_quotation_without_a_source_gets_the_passage_it_is_from(ending, shown):
    source, other = citation(text='Branches connect to the hub.'), citation('Eother', 'Every branch must use two tunnels at once.')
    text = 'Branches use the hub [Etext].\n\nIt says "Every branch must use two tunnels'
    result = plain(text + ending, source, other)
    assert result['answer'] == text + shown
    assert [c.evidence_id for c in result['citations']] == ['Etext', 'Eother']


@pytest.mark.parametrize('answer, changes', [
    ('It says "Every branch must use two tunnels" [Etext].', {'doc_id': 'another document'}),
    ('Use the hub [Etext].\n\nIt says "Every branch must use two tunnels".', {'doc_id': 'another document'}),
    ('It says "Every branch must use two tunnels" [Etext].', {'source_kind': 'derived'}),
    ('It says "Every branch must use two tunnels" [Etext].',
     {'snippet': 'Document: guide.pdf\nSummary: Every branch must use two tunnels.\n\nOther text.'}),
    ('It says "Every branch must use ten tunnels" [Etext].', {}),
    ('It says "very branch must use two" [Etext].', {}),   # not whole words
    ('Run `Every branch must use two tunnels` [Etext].', {}),
])
def test_a_quotation_is_never_credited_to_a_passage_that_does_not_say_it(answer, changes):
    source = citation(text='Branches connect to the hub.')
    other = citation('Eother', SENTENCE).model_copy(update=changes)
    assert plain(answer, source, other)['validation_reason'] == 'unsupported_quote'


def test_a_sentence_from_a_pdf_without_spaces_is_credited_too():
    source, other = citation(text='Other text.'), citation('Eother', 'Theedgeroutersendsitsserialnumbertothecontroller.')
    text = 'It says "Theedgeroutersendsitsserialnumbertothecontroller"'
    assert plain(text + ' [Etext].', source, other)['answer'] == text + ' [Eother] [Etext].'


def test_a_label_in_a_procedure_is_credited_to_the_passage_that_has_it():
    source, other = citation(text='Open the settings page first.'), citation('Eother', 'Shapes: Data tier subnet')
    answer = '"Open the settings page" [Etext]. Then pick the "Data tier subnet" [Etext].'
    result = plain(answer, source, other, require_quotes=True)
    assert result['answer'] == '"Open the settings page" [Etext]. Then pick the "Data tier subnet" [Eother] [Etext].'
    assert plain(answer.replace('tier', 'Tier'), source, other, require_quotes=True)['validation_reason'] == 'unsupported_quote'


def test_the_name_of_a_picture_is_not_the_quotation_a_procedure_needs():
    source = citation(text='[Figure p5-fig-001] Open the settings page.', figure_id='p5-fig-001')
    answer = 'Open the settings, see `p5-fig-001` [Etext].'
    assert plain(answer, source, require_quotes=True)['validation_reason'] == 'unsupported_quote'


def test_a_short_value_is_not_credited_to_another_passage():
    source, other = citation(text='Restore the configuration after 90 seconds.'), citation('Eother', 'Log in within 60 seconds.')
    answer = 'Restore it "after 90 seconds" [Etext], or "within 60 seconds" [Etext].'
    assert plain(answer, source, other, require_quotes=True)['validation_reason'] == 'unsupported_quote'


EDITION = {'family': 'guide', 'revision': '', 'applicability': []}


@pytest.mark.parametrize('required', [False, True])
def test_saurons_own_note_about_a_source_is_not_a_quotation_of_it(required):
    source = citation(edition=EDITION)
    quoted = '"If the status is not READY within 90 seconds" [Etext]. '
    answer = quoted + 'Every passage is marked "document revision unknown; applicability not stated" [Etext].'
    result = plain(answer, source, require_quotes=required)
    assert result['answer'] == quoted + 'Every passage is marked document revision unknown; applicability not stated [Etext].'
    # Nor is it the quotation from the document that a procedure needs.
    assert plain('It is "applicability not stated" [Etext].', source, require_quotes=True)['validation_reason'] == 'unsupported_quote'


@pytest.mark.parametrize('answer', [
    'It is marked "document revision 17.2" [Etext].',               # not what the note says
    'It says "applicability stated" [Etext].',
    'It is "unknown" [Etext].',                                     # too little to be the note
])
def test_a_note_that_sauron_did_not_write_is_still_rejected(answer):
    assert plain(answer, citation(edition=EDITION), require_quotes=True)['validation_reason'] == 'unsupported_quote'
    assert plain('It says "applicability not stated" [Etext].', citation())['validation_reason'] == 'unsupported_quote'


def test_naming_a_supplied_file_needs_no_citation_of_it():
    source, other = citation(), citation('Eother', 'Something else.')
    other.filename = 'other-guide.pdf'
    answer = 'The passages from `other-guide.pdf` are about something else; this one is about restoring [Etext].'
    assert plain(answer, source, other)['answer'] == answer
    assert plain(answer.replace('other-guide', 'third-guide'), source, other)['validation_reason'] == 'unsupported_quote'


def test_the_note_the_model_reads_is_the_note_the_check_knows():
    from src.agent.quote_support import edition_note
    from src.agent.synthesizer import build_evidence_pack
    chunk = RetrievedChunk(text='Restore it.', score=1, metadata=ChunkMetadata(
        doc_id='doc', filename='guide.pdf', doc_type='pdf', chunk_index=0, start_char=0, acl_groups=[]))
    pack = build_evidence_pack({'question': 'q', 'retrieved_chunks': [chunk], 'edition_decisions': {'doc': EDITION}})
    assert edition_note(pack.citations[0].edition) == 'document revision unknown; applicability not stated'
    assert edition_note(pack.citations[0].edition) in pack.model_context


def test_a_note_belongs_to_the_source_it_is_about():
    """Revision A is cited, so revision B is a wrong claim about it. C1 isn't C either."""
    first = citation(edition={'family': 'guide', 'revision': 'A', 'applicability': []})
    second = citation('Eother', 'Something else.', edition={'family': 'guide', 'revision': 'C1', 'applicability': []})
    for wrong in ('"document revision C1" [Etext]', '"document revision C" [Eother]', '"revision C1"'):
        assert plain(f'The guide has {wrong}.', first, second)['response_kind'] != 'answer', wrong
    assert plain('The guide has "document revision C1" [Eother].', first, second)['answer'] == 'The guide has document revision C1 [Eother].'


@pytest.mark.parametrize('name', ['guide.pdf', 'other-guide.pdf'])
def test_the_name_of_a_file_is_not_the_quotation_a_procedure_needs(name):
    source, other = citation(), citation('Eother', 'Something else.')
    source.filename, other.filename = 'guide.pdf', 'other-guide.pdf'
    assert plain(f'Restore it as "{name}" says [Etext].', source, other, require_quotes=True)['validation_reason'] == 'unsupported_quote'


# --- a sentence that runs over two passages, or over a page ----------------------

def cut(*texts, first=4, tier='small', **kw):
    """Passages that follow each other in the document, as they were cut from it."""
    return [citation(f'E{n}', text, chunk_size_tier=tier, page=1, **kw).model_copy(update={'chunk_index': n})
            for n, text in enumerate(texts, first)]


PARTS = ('Read this first. When a pump is replaced, both valves must be closed before',
         'must be closed before the housing is opened, and they stay closed\nuntil the test. Then', 'Then call the desk.')
WHOLE = 'both valves must be closed before the housing is opened, and they stay closed until the test'


@pytest.mark.parametrize('required', [False, True])
@pytest.mark.parametrize('cited, shown', [('[E4]', '[E5] [E4]'), ('[E5]', '[E4] [E5]'), ('[E5][E4]', '[E5][E4]'), ('[E6]', '[E4] [E5] [E6]')])
def test_a_sentence_that_was_cut_in_two_can_be_quoted(cited, shown, required):
    result = plain(f'It says "{WHOLE}" {cited}.', *cut(*PARTS), require_quotes=required)
    assert result['answer'] == f'It says "{WHOLE}" {shown}.', 'the reader finds both halves'
    assert {c.evidence_id for c in result['citations']} >= {'E4', 'E5'}


def test_a_sentence_that_was_cut_in_two_is_never_credited_to_another_document():
    halves = [c.model_copy(update={'doc_id': 'another'}) for c in cut(*PARTS)]
    result = plain(f'It says "{WHOLE}" [Etext].', citation(text='Pumps need care.'), *halves)
    assert result['validation_reason'] == 'unsupported_quote'


def test_a_sentence_can_run_over_three_short_passages():
    parts = cut('The pump is started by the desk,', 'and only by the desk,', 'after both valves were opened.')
    quote = '"The pump is started by the desk, and only by the desk, after both valves were opened"'
    assert plain(f'{quote} [E5].', *parts)['answer'] == f'{quote} [E4] [E6] [E5].'


@pytest.mark.parametrize('change', [
    {'chunk_index': 6}, {'chunk_index': 7}, {'chunk_size_tier': 'medium'}, {'doc_id': 'another'}, {'source_kind': 'derived'}, {'figure_id': 'f1'}])
def test_passages_that_do_not_follow_each_other_are_not_joined(change):
    first, second, _ = cut(*PARTS)
    result = plain(f'It says "{WHOLE}" [E4].', first, second.model_copy(update=change))
    assert result['validation_reason'] == 'unsupported_quote'


@pytest.mark.parametrize('wrong', [WHOLE.replace('closed before', 'closed after'), WHOLE.replace(' and they stay closed', ''), 'alves must be closed before the housing is op'])
def test_a_quotation_over_two_passages_must_be_exact_too(wrong):
    assert plain(f'It says "{wrong}" [E4].', *cut(*PARTS))['validation_reason'] == 'unsupported_quote'


PAGES = ('Pumps are replaced by\nthe night shift, because the\nPlant handbook\n12\n\nRunning the plant\nday shift is needed at the desk.\n'
         'It also tests them.\nPlant handbook\n13\n\nRunning the plant\nThe desk is staffed.')


@pytest.mark.parametrize('texts', [(PAGES,), (PAGES[:80], PAGES[70:]), (PAGES[:68], PAGES[70:])])
def test_a_sentence_that_runs_over_a_page_can_be_quoted_without_the_running_titles(texts):
    quote = '"replaced by the night shift, because the day shift is needed at the desk"'
    result = plain(f'They are {quote} {"".join(f"[E{n}]" for n in range(4, 4 + len(texts)))}.', *cut(*texts))
    assert result['response_kind'] == 'answer'


@pytest.mark.parametrize('text', [
    PAGES.replace('\nRunning the plant\nday', '\nUnless a valve leaks, the\nday'),   # a line of the text itself
    PAGES.replace('\n12\n\n', '\n\n').replace('\n13\n\n', '\n\n'),                  # no page number, so no page break
    PAGES.replace('\n12\n\n', '\n12\n'),                                            # nor here
    PAGES.replace('Plant handbook\n12', 'Never alone\n12'),
    'Read this.\nOverview\nRunning the plant\n' + PAGES.replace('\n12\n\n', '\n\n').replace('\n13\n\n', '\n\n'),
    # A sentence or a step that the document has twice is no title either.
    PAGES.replace('because the\n', 'because the\nDo not hurry.\n').replace('It also', 'Do not hurry.\nIt also'),
    PAGES.replace('because the\n', 'because the\n2. Do not hurry\n').replace('It also', '2. Do not hurry\nIt also'),
])
def test_other_lines_cannot_be_left_out_of_a_quotation(text):
    quote = '"replaced by the night shift, because the day shift is needed at the desk"'
    assert plain(f'They are {quote} [E4].', *cut(text))['validation_reason'] == 'unsupported_quote'


def test_a_line_is_not_a_title_because_a_passage_starts_within_the_one_before_it():
    """The passage of another size has the same line after the end of a cut one."""
    text = PAGES.replace('because the\n', 'because the\npeople who usually do this on the\n')
    other = cut(text[text.index('shift, because'):], first=1, tier='medium')[0].model_copy(update={'evidence_id': 'Eother'})
    quote = '"replaced by the night shift, because the day shift is needed at the desk"'
    assert plain(f'They are {quote} [E4].', *cut(text), other)['validation_reason'] == 'unsupported_quote'
    whole = quote.replace('because the', 'because the people who usually do this on the')
    assert plain(f'They are {whole} [E4].', *cut(text), other)['response_kind'] == 'answer'


BACKUP = ('Note\nFrom release 4.2, the nightly backup of the site controller stops when disk usage exceeds the designated limit. '
          'When that happens, free some space first. The administrator can ensure that usage at /srv/data/ remains below 80%.\n'
          '• Click Create Archive.\n• (Optional) Enter a comment for the archive\nDo not restart the controller while an archive is created.')


@pytest.mark.parametrize('written, shown', [
    # Two sentences joined
    ('From release 4.2, the nightly backup of the site controller stops… The administrator can ensure that usage at /srv/data/ remains below 80%',
     '"From release 4.2, the nightly backup of the site controller stops" … "The administrator can ensure that usage at /srv/data/ remains below 80%"'),
    ('the nightly backup of the site controller stops ... [...] free some space first.',
     '"the nightly backup of the site controller stops" … "free some space first."'),
    # A full stop or an article that the document doesn't have, one it does, and another form of a word
    ('(Optional) Enter a comment for the archive. Do not restart the controller while an archive is created.',
     '"(Optional) Enter a comment for the archive Do not restart the controller while an archive is created."'),
    ('the nightly backup of the site controller stops when the disk usage exceeds the designated limits',
     '"the nightly backup of the site controller stops when disk usage exceeds the designated limit."'),
    ('nightly backup of site controller stops when disk usage exceeds designated limit',
     '"nightly backup of the site controller stops when disk usage exceeds the designated limit."'),
])
def test_a_quotation_with_harmless_changes_gets_the_words_of_the_document(written, shown):
    result = plain(f'Before you start: "{written}" [Etext]', citation(text=BACKUP), require_quotes=True)
    assert result['answer'] == f'Before you start: {shown} [Etext]' and not result['warnings']


@pytest.mark.parametrize('written', [
    'the nightly backup of the site controller stops when disk usage exceeds 70% of the designated limit',   # adds a number
    'From release 4.3, the nightly backup of the site controller stops when disk usage exceeds the limit',    # another number
    'Do restart the controller while an archive is created.',                                                 # lost its "not"
    'the nightly backup of the site controller never stops when disk usage exceeds the designated limit',     # adds a "never"
    'the nightly backup of the site controller starts when disk usage exceeds the designated limit',          # another word
    'The administrator must ensure that usage at /srv/data/ remains below 80%',                               # "can" became "must"
    'From release 4.2, the nightly backup of the site controller stops… The administrator can ensure that usage at /srv/data/ remains below 90%',  # one part is wrong
    'backup of the controller',                                                                               # too short to tell
    'the controller site of backup nightly the stops usage disk when',                                        # another order
    'From release 4.2, the nightly backup of the controller site stops when disk usage exceeds the designated limit', # two words swapped
])
def test_a_quotation_that_says_something_else_is_not_corrected(written):
    assert plain(f'It says "{written}" [Etext].', citation(text=BACKUP), require_quotes=True)['validation_reason'] == 'unsupported_quote'


ROOMS = ('To keep the rooms for tools (such as pumps\nand valves) and people (the night shift), all the doors, that is, all the gates, are closed.\n'
         'Visitors may not open a gate after the last round. ' + 'The desk is staffed. ' * 20 + 'Ask the plant manager for a key and a lamp.')


@pytest.mark.parametrize('written, shown', [
    ('To keep the rooms for tools… and people…, all the doors, that is, all the gates, are closed.',
     '"To keep the rooms for tools" … "and people" … "all the doors, that is, all the gates, are closed"'),
    ('the rooms for tools [...] and people ... all the doors', '"the rooms for tools" … "and people" … "all the doors"'),
])
def test_what_is_left_out_of_a_sentence_can_stand_between_short_parts(written, shown):
    result = plain(f'It says "{written}" [Etext]', citation(text=ROOMS))
    assert result['answer'] == f'It says {shown} [Etext]' and not result['warnings']


@pytest.mark.parametrize('written', [
    'Visitors may … open a gate after the last round',                       # left out a "not"
    'and people … To keep the rooms for tools … are closed',                 # another order
    'Visitors may not open a gate after the last round … a lamp',            # from another place
    'and people … the doors',                                                # only short parts, which stand everywhere
    'To keep the rooms for tools… and guests…, all the doors, that is, all the gates, are closed.',
])
def test_parts_that_do_not_belong_together_are_no_quotation(written):
    assert plain(f'It says "{written}" [Etext].', citation(text=ROOMS), require_quotes=True)['validation_reason'] == 'unsupported_quote'


def test_the_corrected_quotation_names_its_passage_and_stays_in_its_document():
    source, other = citation('Ebackup', BACKUP), citation('Eother', 'Something else.')
    written = 'nightly backup of site controller stops when disk usage exceeds designated limit'
    assert '[Ebackup]' in plain(f'It says "{written}" [Eother].', source, other)['answer']
    other.doc_id, other.filename = 'doc-2', 'other.pdf'
    assert plain(f'It says "{written}" [Eother].', source, other)['validation_reason'] == 'unsupported_quote'


def test_commands_are_never_corrected():
    source = citation(text='Run show the system status of all devices in the site to check it.')
    answer = 'Run `show system status of all devices in site` [Etext].'
    assert plain(answer, source)['validation_reason'] == 'unsupported_quote'


GOOD = ('To create an archive, open the controller and check the space first. "Click Create Archive." [E1] Then wait until the '
        'archive is listed. Keep the archive on another machine, because the controller only keeps the last ones [E1].')


def twice(monkeypatch, *drafts, intent='procedure', question='How do I create an archive?'):
    from src.agent import synthesizer, quote_support
    state = {'question': question, 'technical_intent': intent, 'answer_profile': snapshot('test', 1, AnswerProfile(name='test'))}
    pack = EvidencePack(context='source', citations=[citation(text=BACKUP)], aliases={'E1': 'Etext'})
    monkeypatch.setattr(synthesizer, 'build_evidence_pack', lambda _: pack)
    monkeypatch.setattr(quote_support, 'retrieve_quote_support', lambda *args: None)
    generator = MagicMock(side_effect=['SAURON_STATUS: answer\n' + draft for draft in drafts])
    monkeypatch.setattr(synthesizer, 'generate', generator)
    result = synthesize_answer(state)
    return result, generator.call_count


def test_a_harmless_change_needs_no_second_try(monkeypatch):
    result, tries = twice(monkeypatch, GOOD.replace('Click Create Archive.', 'the nightly backup of site controller stops when disk usage exceeds the designated limit'))
    assert tries == 1 and result['response_kind'] == 'answer'
    assert '"the nightly backup of the site controller stops when disk usage exceeds the designated limit."' in result['answer']


def test_only_the_quotation_that_fails_twice_is_left_out(monkeypatch):
    wrong = ' Afterwards "restart the controller at once" [E1].'
    result, tries = twice(monkeypatch, GOOD + wrong, GOOD + wrong)
    assert tries == 2 and result['response_kind'] == 'answer' and result['citations']
    assert 'restart the controller' not in result['answer'] and '"Click Create Archive."' in result['answer']
    assert 'Afterwards *(quotation left out: not found word for word in the cited passages)* [Etext].' in result['answer']
    assert result['warnings'] == ['1 quotation or command was left out of this answer, because it was not found word for word in the passages cited there. '
                                  'The place is marked. Check the source next to it.']


def test_a_command_that_is_not_in_the_documents_is_left_out_too(monkeypatch):
    wrong = ' Then run `erase archive all` [E1] and `reload now` [E1].'
    result, _ = twice(monkeypatch, GOOD + wrong, GOOD + wrong)
    assert 'erase' not in result['answer'] and 'reload' not in result['answer']
    assert result['answer'].count('*(command left out: not found word for word in the cited passages)*') == 2
    assert result['warnings'][0].startswith('2 quotations or commands were left out')


def test_the_try_that_loses_less_is_shown(monkeypatch):
    one, two = ' Then run `erase one` [E1].', ' Then run `erase one` [E1] and `erase two` [E1].'
    first, _ = twice(monkeypatch, 'First try. ' + GOOD + one, 'Second try. ' + GOOD + two)
    assert first['answer'].startswith('First try.') and first['warnings'][0].startswith('1 ')
    same, _ = twice(monkeypatch, 'First try. ' + GOOD + one, 'Second try. ' + GOOD + one)
    assert same['answer'].startswith('Second try.')


@pytest.mark.parametrize('draft', [
    'Run `erase all` [E1].',                                                                          # nothing would be left
    GOOD.replace('"Click Create Archive."', '"Press the red button"'),                                 # no exact quotation is left
    GOOD + ' Use `a1` [E1], `a2` [E1], `a3` [E1] and `a4` [E1].',                                      # most of it is made up
])
def test_an_answer_that_does_not_hold_is_still_refused(monkeypatch, draft):
    result, tries = twice(monkeypatch, draft, draft)
    assert tries == 2 and result['response_kind'] == 'insufficient_evidence' and not result['citations']
    assert 'guide.pdf' in result['answer']  # where to look


@pytest.mark.parametrize('draft', ['The archive is made with `erase archive all` [E1].',
                                   'The archive is made with `erase archive all` [E1] and `reload now` [E1].'])
def test_an_answer_of_gaps_is_no_answer(monkeypatch, draft):
    assert twice(monkeypatch, draft, draft, intent='', question='What is an archive?')[0]['response_kind'] == 'insufficient_evidence'


def test_a_question_about_directions_is_never_answered_with_a_gap(monkeypatch):
    draft = GOOD + ' Traffic flows "from the controller to the archive" [E1].'
    assert twice(monkeypatch, draft, draft, intent='', question='In which direction does traffic flow?')[0]['response_kind'] == 'insufficient_evidence'


def test_the_reason_for_a_refusal_is_the_real_one(monkeypatch):
    result, _ = twice(monkeypatch, *['Open the controller and create an archive there [E1].'] * 2)
    assert 'without a quotation' in result['answer'] and 'could not verify' not in result['answer']


def test_a_left_out_place_in_a_list_or_table_keeps_the_layout(monkeypatch):
    draft = GOOD + '\n\n| Step | Command |\n|---|---|\n| Check | `erase archive all` [E1] |\n\n1. Run `reload now` [E1].\n2. Wait [E1].'
    result, _ = twice(monkeypatch, draft, draft)
    assert '| Check | *(command left out: not found word for word in the cited passages)* [Etext] |' in result['answer']
    assert '1. Run *(command left out: not found word for word in the cited passages)* [Etext].\n2. Wait [Etext].' in result['answer']


STEPS = ('The router’s speed test uses the SD-WAN control plane.\n1. From the menu, choose Tools > Operational Commands.\n'
         '2. Do one of the following:\n• For one device, click ... adjacent to the device.\n'
         'This file has a name similar to host-20210602.tar.gz, where the numeric field is the date.\nRun show control connections detail to check it.')


@pytest.mark.parametrize('answer', [
    'It says "The router\'s speed test uses the SD-WAN control plane." [Etext]',                          # another apostrophe
    'It says "The router’s speed test uses the SD\u2011WAN control plane." [Etext]',                     # another hyphen
    '> "1. From the menu, choose Tools > Operational Commands.\n> 2. Do one of the following:\n> • For one device, click ... adjacent to the device." [Etext]',
])
def test_signs_that_only_look_different_are_no_difference(answer):
    assert plain(answer, citation(text=STEPS), require_quotes=True)['answer'] == answer


def test_an_ellipsis_of_the_document_does_not_split_the_quotation():
    answer = 'Then "For one device click ... adjacent to the device" [Etext].'
    assert plain(answer, citation(text=STEPS))['answer'] == 'Then "For one device, click ... adjacent to the device." [Etext].'


def test_a_word_that_leads_into_the_quotation_moves_out_of_it():
    answer = 'You get a file "with a name similar to host-20210602.tar.gz, where the numeric field is the date" [Etext].'
    assert plain(answer, citation(text=STEPS), require_quotes=True)['answer'] == (
        'You get a file with "a name similar to host-20210602.tar.gz, where the numeric field is the date." [Etext].')
    never = answer.replace('"with', '"never')
    assert plain(never, citation(text=STEPS), require_quotes=True)['validation_reason'] == 'unsupported_quote'


def test_a_command_without_a_source_gets_the_passage_it_is_in():
    source, start = citation(text=STEPS), 'The control plane is described [Etext].\n\n'
    result = plain(start + 'Run `show control connections detail` first.', source, citation('Eother', 'Other text.'), require_quotes=True)
    assert result['answer'] == start + 'Run `show control connections detail` [Etext] first.'
    for other in ('show control', 'show control connections all', 'Show control connections detail', 'show control connections detai'):
        assert plain(start + f'Run `{other}` first.', source, require_quotes=True)['validation_reason'] == 'unsupported_quote', other


def test_a_command_can_be_copied():
    source = citation(text='Run show control-connections --all to check it.')
    answer = 'Run `show control\u2011connections --all` [Etext].\n\n```\nshow control\u2010connections --all\n```'
    assert plain(answer, source, require_quotes=True)['answer'] == answer.replace('\u2011', '-').replace('\u2010', '-')


def test_a_long_answer_does_not_clean_up_every_passage_for_every_quotation(monkeypatch):
    """An overview with 60 quotations from 200,000 characters took minutes to check."""
    import types
    import unicodedata
    from src.agent import quote_support
    cleaned = []
    monkeypatch.setattr(quote_support, "unicodedata", types.SimpleNamespace(
        normalize=lambda form, text: cleaned.append(len(text)) or unicodedata.normalize(form, text)))
    supplied = [Citation(doc_id="guide", filename="guide.pdf", doc_type="pdf", relevance=1, chunk_index=i, chunk_size_tier="large",
                         source_kind="document", evidence_id=f"E{i}", snippet=f"Passage {i} of the run. " + f"Site {i} has an uplink of {i} Gbps today. " * 40)
                for i in range(20)]
    answer = "\n\n".join(f'- "Site {i} has one uplink of {i} Gbps today and nothing else" [E{i}]' for i in range(20))
    quote_support.correct_quotations(answer, supplied)
    quote_support.drop_quotation_marks(answer, supplied, supplied)
    quote_support.credit_quotations(answer, supplied)
    size = sum(len(c.snippet) for c in supplied)
    assert sum(cleaned) < 60 * size, f"{sum(cleaned) / size:.0f} times the text of all passages"
