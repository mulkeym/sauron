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


def note(look_up=COMPLETE, form='none', situation='none'):
    return f'SITUATION: {situation}\nFORM: {form}\nLOOK UP: {look_up}'


@pytest.fixture
def model(monkeypatch):
    calls = []

    def generate(system_prompt, user_prompt, **kwargs):
        calls.append(user_prompt)
        if isinstance(generate.reply, Exception):
            raise generate.reply
        return generate.reply
    generate.reply = note()
    generate.calls = calls
    monkeypatch.setattr(followup, 'generate', generate)
    return generate


@pytest.mark.asyncio
async def test_follow_up_becomes_a_complete_question(model):
    assert await followup.resolve('explain step 2', HISTORY) == Asked(COMPLETE, True)
    assert 'Attach the template' in model.calls[0] and 'explain step 2' in model.calls[0]
    assert '/api/v1/files/' not in model.calls[0] and 'base64' not in model.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('repeated', ['explain zero trust to me', 'Explain zero trust to me.', '"explain zero trust to me"'])
async def test_a_complete_question_stays_as_typed_but_keeps_earlier_wishes(model, repeated):
    model.reply = note(repeated, 'At most three bullet points', 'Works at the Oslo office')
    assert await followup.resolve('explain zero trust to me', HISTORY) == Asked(
        'explain zero trust to me', True, 'At most three bullet points', 'Works at the Oslo office')


@pytest.mark.asyncio
@pytest.mark.parametrize('nothing', ['none', 'None.', '(none)', '', '-', 'n/a'])
async def test_parts_without_content_are_empty(model, nothing):
    model.reply = note(COMPLETE, nothing, nothing)
    assert await followup.resolve('explain step 2', HISTORY) == Asked(COMPLETE, True)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [LLMTimeoutError('late'), RuntimeError('odd'), '', '   ', 'LOOK UP:', 'LOOK UP: none\nFORM: a table',
                                   'LOOK UP: ' + 'x' * 1001, 'It is about the template.', 'FORM: a table'])
async def test_without_a_usable_reply_the_conversation_stays_attached(model, reply):
    model.reply = reply
    assert await followup.resolve('explain step 2', HISTORY) == Asked('explain step 2', False)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', ['SITUATION: none\nFORM: a table\nLOOK UP: {}', 'LOOK UP: {}\nFORM: a table\nSITUATION: none', '**LOOK UP:** {}\n\n**FORM:** a table\n\n**SITUATION:** none',
                                   'Look up: "{}"\nForm: a table', '- LOOK UP: {}\n- FORM: a table\n- SITUATION: none', 'LOOK UP:\n{}\nFORM:\na table\nSITUATION:\nnone'])
async def test_the_parts_are_found_however_the_reply_is_laid_out(model, reply):
    model.reply = reply.format(COMPLETE)
    assert await followup.resolve('explain step 2', HISTORY) == Asked(COMPLETE, True, 'a table')


@pytest.mark.asyncio
async def test_quotes_and_backslashes_survive(model):
    model.reply = note(r'What does "show run | inc \d+" print on C:\new?')
    assert (await followup.resolve('and that one?', HISTORY)).question == r'What does "show run | inc \d+" print on C:\new?'


@pytest.mark.asyncio
@pytest.mark.parametrize('request_text', ['What does "show route *" print?\nAnd show arp *', '*.cfg files: where are they kept?', '_id_ column: what is it?'])
async def test_stars_and_underscores_of_a_command_survive(model, request_text):
    for reply in (note(request_text), f'**LOOK UP:** {request_text}\n**FORM:** none', f'**LOOK UP: {request_text}**\n**FORM: none**'):
        model.reply = reply
        assert await followup.resolve('and that one?', HISTORY) == Asked(request_text, True)


@pytest.mark.asyncio
async def test_line_breaks_survive(model):
    question = 'Product: Catalyst SD-WAN\nHow do I add it?'
    model.reply = note('Product: Catalyst SD-WAN How do I add it?')
    assert (await followup.resolve(question, HISTORY)).question == question
    model.reply = note('Product: Catalyst SD-WAN\nHow do I add an edge?')
    assert (await followup.resolve(question, HISTORY)).question == 'Product: Catalyst SD-WAN\nHow do I add an edge?'


@pytest.mark.asyncio
@pytest.mark.parametrize('typed', ['draw that in mermaid', 'the same with pictures please'])
async def test_a_wish_for_a_drawing_is_never_lost_from_the_search(model, typed):
    """Sauron looks for these words in the question. Without them it draws and shows nothing."""
    model.reply = note('How are the Oslo offices connected?', 'As a drawing')
    assert (await followup.resolve(typed, HISTORY)).question == f'How are the Oslo offices connected? ({typed})'
    model.reply = note('How are the Oslo offices connected? Show a Mermaid diagram with pictures.')
    assert '(' not in (await followup.resolve(typed, HISTORY)).question


@pytest.mark.asyncio
async def test_a_number_the_person_never_wrote_is_not_their_situation(model):
    """The assistant's guess at a version must not come back as something the person said."""
    said = [{'role': 'user', 'content': 'We run version 17.9 in Oslo.'}, {'role': 'assistant', 'content': 'Version 20.1 is newer.'}]
    model.reply = note(COMPLETE, 'none', 'Oslo, version 17.9')
    assert (await followup.resolve('explain step 2', said)).situation == 'Oslo, version 17.9'
    model.reply = note(COMPLETE, 'a table', 'Oslo, version 20.1')
    assert await followup.resolve('explain step 2', said) == Asked(COMPLETE, True, 'a table')


ORDERS = [{'role': 'user', 'content': 'which printers did we order?'},
          {'role': 'assistant', 'content': 'Two:\n\n| **Date** | Model | Total price |\n|---|:---:|---|\n| May 2 | LP 400 | $90 |'},
          {'role': 'user', 'content': 'who are the admins?'},
          {'role': 'assistant', 'content': '| Name | Role |\n|---|---|\n| Kim | admin |\n\nTotal: 1'}]


@pytest.mark.asyncio
@pytest.mark.parametrize('form, columns', [
    ('A table with the columns model and total price', ('Date', 'Model', 'Total price')),
    ('A table with Name, Role and Phone', ('Name', 'Role')),
    ('A table with city and country', ()), ('In German', ()), ('none', ())])
async def test_headings_of_the_table_that_is_meant_are_copied(model, form, columns):
    model.reply = note(COMPLETE, form)
    assert (await followup.resolve('same table please', ORDERS)).columns == columns


def test_what_the_writing_step_is_told():
    assert Asked('Q?', True).note('Q?') == '' == Asked('explain step 2', False).note('explain step 2')
    told = Asked('Which scanners did we order?', True, 'A table with model and price', 'Works in Oslo', ('Date', 'Model')).note('and scanners?')
    assert 'and scanners?' in told and 'A table with model and price' in told and 'Works in Oslo' in told and 'Date | Model' in told
    assert 'own words' not in Asked('Q?', True, 'In German').note('Q?')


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


@pytest.mark.asyncio
async def test_everything_the_person_wrote_counts_however_long_ago(model):
    history = [{'role': 'user', 'content': 'Always answer in German. What is a hub?'}, {'role': 'assistant', 'content': 'FIRST ANSWER'}]
    for number in range(30):
        history += [{'role': 'user', 'content': f'question {number}'}, {'role': 'assistant', 'content': f'answer {number} ' + 'c' * 3000}]
    await followup.resolve('what is a spoke?', history)
    assert 'Always answer in German' in model.calls[0] and 'question 7' in model.calls[0]
    assert 'answer 29' in model.calls[0] and 'answer 26' in model.calls[0] and 'answer 25' not in model.calls[0] and 'FIRST ANSWER' not in model.calls[0]
    assert model.calls[0].index('question 7') < model.calls[0].index('question 8')


@pytest.mark.asyncio
async def test_a_very_long_chat_stays_within_bounds(model):
    history = [{'role': 'user', 'content': f'START{n} ' + 'x' * 5000 + f' END{n}'} for n in range(60)]
    await followup.resolve('and now?', history)
    assert 'START59' in model.calls[0] and 'END59' in model.calls[0] and 'START0 ' not in model.calls[0]
    assert len(model.calls[0]) < 18_000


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


def test_the_note_reaches_the_answer_but_not_the_search():
    state = {'question': 'What is a spoke?', 'conversation': HISTORY, 'stands_alone': True, 'chat_note': 'Wanted: In German'}
    assert retrieval_question(state) == 'What is a spoke?'
    assert synthesis_question(state) == 'What is a spoke?\nWanted: In German'


def test_a_version_in_the_note_is_not_said_twice():
    said = [{'role': 'user', 'content': 'We are on version 17.9. What is a TLOC?'}]
    state = {'question': 'How is traffic encrypted?', 'conversation': said, 'stands_alone': True}
    assert synthesis_question(state).count('17.9') == 1
    assert synthesis_question({**state, 'chat_note': 'Situation: version 17.9'}).count('17.9') == 1


def test_details_given_earlier_reach_the_answer_but_not_the_search():
    said = [{'role': 'user', 'content': 'We are on version 17.9 in the lab. What is a TLOC?'}, {'role': 'assistant', 'content': 'Version 20.1 has them.'}]
    state = {'question': 'How is traffic encrypted?', 'conversation': said, 'stands_alone': True}
    assert retrieval_question(state) == 'How is traffic encrypted?'
    text = synthesis_question(state)
    assert text.startswith('How is traffic encrypted?') and '17.9' in text and 'lab' in text
    assert '20.1' not in text and 'TLOC' not in text
    assert synthesis_question({**state, 'question': 'Is 17.9 in the lab encrypted?'}) == 'Is 17.9 in the lab encrypted?'
