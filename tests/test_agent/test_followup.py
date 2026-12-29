import pytest

from src.agent import followup
from src.generation.llm_client import LLMTimeoutError

HISTORY = [{'role': 'user', 'content': 'How do I add an edge?'},
           {'role': 'assistant', 'content': '1. Register it.\n2. Attach the template.\n\n'
            '![Edge \\[lab\\] — page 4](/api/v1/files/abc/content)\n\n![Two](data:image/png;base64,AAAA)'}]


@pytest.fixture
def model(monkeypatch):
    calls = []

    def generate(system_prompt, user_prompt, **kwargs):
        calls.append(user_prompt)
        if isinstance(generate.reply, Exception):
            raise generate.reply
        return generate.reply
    generate.reply = 'How do I attach the template when adding an edge?'
    generate.calls = calls
    monkeypatch.setattr(followup, 'generate', generate)
    return generate


@pytest.mark.asyncio
async def test_follow_up_becomes_a_complete_question(model):
    assert await followup.standalone_question('explain step 2', HISTORY) == 'How do I attach the template when adding an edge?'
    assert 'Attach the template' in model.calls[0] and 'explain step 2' in model.calls[0]
    assert '/api/v1/files/' not in model.calls[0] and 'base64' not in model.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [LLMTimeoutError('late'), RuntimeError('odd'), '', '   ', 'x' * 1001])
async def test_follow_up_falls_back_to_the_original(model, reply):
    model.reply = reply
    assert await followup.standalone_question('explain step 2', HISTORY) == 'explain step 2'


@pytest.mark.asyncio
async def test_line_breaks_survive(model):
    question = 'Product: Catalyst SD-WAN\nHow do I add an edge?'
    model.reply = ' Product: Catalyst SD-WAN How do I add an edge? '
    assert await followup.standalone_question(question, HISTORY) == question
    model.reply = '\nProduct: Catalyst SD-WAN\nHow do I attach the template?\n'
    assert await followup.standalone_question(question, HISTORY) == 'Product: Catalyst SD-WAN\nHow do I attach the template?'


@pytest.mark.asyncio
@pytest.mark.parametrize('question, history', [
    ('How do I add an edge?', []),
    ('And on Tuesday?', [{'role': 'user', 'content': 'An unanswered question'}]),
    ('Why does this fail?\n' + 'interface ge0/0\n' * 80, HISTORY),
])
async def test_no_model_call_when_there_is_nothing_to_resolve(model, question, history):
    assert await followup.standalone_question(question, history) == question
    assert model.calls == []


@pytest.mark.asyncio
async def test_end_of_a_long_answer_is_kept_and_old_ones_are_shortened(model):
    history = [{'role': 'assistant', 'content': 'OLD' + 'a' * 5000 + 'OLD-END'}, {'role': 'user', 'content': 'next'},
               {'role': 'assistant', 'content': 'b' * 9000 + 'STEP 9'}]
    await followup.standalone_question('explain step 9', history)
    assert 'STEP 9' in model.calls[0] and 'OLD-END' not in model.calls[0]
