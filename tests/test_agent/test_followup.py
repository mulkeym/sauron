"""Whether a message needs the conversation, and the complete question if it does."""
import pytest

from src.agent import followup
from src.agent.classifier import classify_query
from src.agent.followup import Asked
from src.agent.strategies.technical import retrieval_question
from src.agent.synthesizer import synthesis_question
from src.generation.llm_client import LLMTimeoutError

HISTORY = [{'role': 'user', 'content': 'How do I add an edge?'},
           {'role': 'assistant', 'content': '1. Register it.\n2. Attach the template.\n\n'
            '![Edge \\[lab\\] — page 4](/api/v1/files/abc/content)\n\n![Two](data:image/png;base64,AAAA)'}]
COMPLETE = 'How do I attach the template when adding an edge?'


@pytest.fixture
def model(monkeypatch):
    calls = []

    def generate(system_prompt, user_prompt, **kwargs):
        calls.append(user_prompt)
        if isinstance(generate.reply, Exception):
            raise generate.reply
        return generate.reply
    generate.reply = f'FOLLOW-UP: {COMPLETE}'
    generate.calls = calls
    monkeypatch.setattr(followup, 'generate', generate)
    return generate


@pytest.mark.asyncio
async def test_follow_up_becomes_a_complete_question(model):
    assert await followup.resolve('explain step 2', HISTORY) == Asked(COMPLETE, True)
    assert 'Attach the template' in model.calls[0] and 'explain step 2' in model.calls[0]
    assert '/api/v1/files/' not in model.calls[0] and 'base64' not in model.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', ['NEW', ' new.\n', '**NEW**', 'NEW: What is zero trust?', 'NEW\nWhat does zero trust mean?'])
async def test_a_new_subject_stays_as_typed(model, reply):
    model.reply = reply
    assert await followup.resolve('explain zero trust to me', HISTORY) == Asked('explain zero trust to me', True)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [LLMTimeoutError('late'), RuntimeError('odd'), '', '   ', 'FOLLOW-UP:', 'FOLLOW-UP: ' + 'x' * 1001,
                                   'It is about the template.', 'NEWS about it'])
async def test_without_a_usable_reply_the_conversation_stays_attached(model, reply):
    model.reply = reply
    assert await followup.resolve('explain step 2', HISTORY) == Asked('explain step 2', False)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', ['FOLLOW-UP: {}', 'Follow-up: {}', '**FOLLOW-UP:** {}', 'FOLLOW-UP\n{}', 'FOLLOW UP: "{}"'])
async def test_the_question_is_found_however_the_reply_is_laid_out(model, reply):
    model.reply = reply.format(COMPLETE)
    assert (await followup.resolve('explain step 2', HISTORY)).question == COMPLETE


@pytest.mark.asyncio
async def test_line_breaks_survive(model):
    question = 'Product: Catalyst SD-WAN\nHow do I add it?'
    model.reply = 'FOLLOW-UP: Product: Catalyst SD-WAN How do I add it? '
    assert await followup.resolve(question, HISTORY) == Asked(question, True)
    model.reply = 'FOLLOW-UP:\nProduct: Catalyst SD-WAN\nHow do I add an edge?\n'
    assert (await followup.resolve(question, HISTORY)).question == 'Product: Catalyst SD-WAN\nHow do I add an edge?'


@pytest.mark.asyncio
@pytest.mark.parametrize('question', [
    'list files', 'What files are available?', 'which pdf files do you have?', 'please list all documents',
    'show me all diagrams', 'which diagrams do you have?', 'What files are in the Network dataset?'])
async def test_requests_that_say_it_all_never_reach_the_model(model, question):
    assert await followup.resolve(question, HISTORY) == Asked(question, True)
    assert model.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('question', ['show me those files', 'list the files about it', 'what files are there about that?',
                                      'show me the diagrams', 'are there any diagrams?', 'list the other files'])
async def test_requests_that_point_at_something_do(model, question):
    await followup.resolve(question, HISTORY)
    assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_first_question_needs_no_model(model):
    assert await followup.resolve('How do I add an edge?', []) == Asked('How do I add an edge?', True)
    assert await followup.resolve('And on Tuesday?', [{'role': 'assistant', 'content': 'Hello!'}]) == Asked('And on Tuesday?', True)
    assert model.calls == []


@pytest.mark.asyncio
async def test_a_question_whose_answer_failed_still_counts(model):
    history = [{'role': 'user', 'content': 'How do I add an edge?'}, {'role': 'assistant', 'content': ''}]
    assert (await followup.resolve('try again', history)).question == COMPLETE
    assert 'How do I add an edge?' in model.calls[0]


@pytest.mark.asyncio
async def test_pasted_output_is_not_rewritten(model):
    question = 'Why does this fail?\n' + 'interface ge0/0\n' * 80
    assert await followup.resolve(question, HISTORY) == Asked(question, False)
    assert model.calls == []


@pytest.mark.asyncio
async def test_end_of_a_long_answer_is_kept_and_old_ones_are_shortened(model):
    history = [{'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'OLD' + 'a' * 5000 + 'OLD-END'},
               {'role': 'user', 'content': 'next'}, {'role': 'assistant', 'content': 'b' * 9000 + 'STEP 9'}]
    await followup.resolve('explain step 9', history)
    assert 'STEP 9' in model.calls[0] and 'OLD-END' not in model.calls[0]


def test_nothing_is_attached_to_a_question_that_stands_alone(monkeypatch):
    """After "How do I add an edge?" every question was searched together with it, as a how-to question."""
    from src.agent import classifier
    asked = []
    monkeypatch.setattr(classifier, 'generate', lambda **kw: asked.append(kw['user_prompt']) or '{"query_type": "lookup"}')
    state = {'question': 'explain zero trust', 'conversation': HISTORY}
    assert 'add an edge' in retrieval_question(state) and classify_query(state)['technical_intent'] == 'procedure'
    state['stands_alone'] = True
    assert retrieval_question(state) == synthesis_question(state) == 'explain zero trust'
    assert classify_query(state)['technical_intent'] == '' and asked[-1] == 'Question: explain zero trust'


def test_details_given_earlier_reach_the_answer_but_not_the_search():
    said = [{'role': 'user', 'content': 'We are on version 17.9 in the lab. What is a TLOC?'}, {'role': 'assistant', 'content': 'Version 20.1 has them.'}]
    state = {'question': 'How is traffic encrypted?', 'conversation': said, 'stands_alone': True}
    assert retrieval_question(state) == 'How is traffic encrypted?'
    text = synthesis_question(state)
    assert text.startswith('How is traffic encrypted?') and '17.9' in text and 'lab' in text
    assert '20.1' not in text and 'TLOC' not in text
    assert synthesis_question({**state, 'question': 'Is 17.9 in the lab encrypted?'}) == 'Is 17.9 in the lab encrypted?'
