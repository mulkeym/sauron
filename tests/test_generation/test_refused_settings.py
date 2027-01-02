"""Models differ in which request settings they accept. A refused optional
setting is left out and the question is still answered."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.admin import routes
from src.config import settings
from src.generation import accepted_settings, llm_client as llm
from tests.panel import TOKEN

HARBOR = '{"error":{"message":"These options require a native upstream endpoint: %s","param":null,"code":"400"}}'
OPENAI = '{"error":{"message":"Unsupported parameter: \'%s\' is not supported with this model.","param":"%s"}}'
PYDANTIC = '{"detail":[{"type":"extra_forbidden","loc":["body","%s"],"msg":"Extra inputs are not permitted"}]}'


class Gateway:
    """A model server on this machine that refuses what a test tells it to."""

    def __init__(self):
        self.requests = []
        self.headers = {}
        self.refuse = lambda payload: None  # returns (status, body) to refuse
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                gateway.requests.append(payload)
                status, body = gateway.refuse(payload) or (200, None)
                kind = 'application/json'
                if body is None and payload.get('stream'):
                    kind = 'text/event-stream'
                    chunk = {'choices': [{'delta': {'content': 'An answer.'}, 'finish_reason': 'stop'}]}
                    body = f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'
                elif body is None:
                    body = json.dumps({'choices': [{'message': {'content': 'An answer.'}, 'finish_reason': 'stop'}]})
                self.send_response(status)
                self.send_header('Content-Type', kind)
                for name, value in gateway.headers.items():
                    self.send_header(name, value)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self):
                body = json.dumps({'data': [{'id': 'first'}, {'id': 'chosen'}, {'id': '<b>odd</b>'}]})
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def refuses(self, *names, body=HARBOR, status=400):
        """Refuse every listed setting that is present, all in one message."""
        def refuse(payload):
            found = [n for n in names if n in payload]
            return (status, body.replace('%s', ', '.join(found))) if found else None
        self.refuse = refuse


@pytest.fixture
def gateway(monkeypatch):
    server = Gateway()
    monkeypatch.setattr(accepted_settings, '_refused', {})
    monkeypatch.setattr(settings, 'vllm_base_url', server.url)
    monkeypatch.setattr(settings, 'vllm_model_name', 'chosen')
    monkeypatch.setattr(settings, 'vllm_api_key', '')
    monkeypatch.setattr(settings, 'llm_reasoning_effort', 'default')
    monkeypatch.setattr(settings, 'llm_answer_thinking', 'default')
    monkeypatch.setattr(settings, 'llm_reasoning_adapter', 'vllm_template')
    yield server
    server.server.shutdown()
    server.server.server_close()


CALLS = {
    'answer': lambda: llm.generate('Rules', 'Question'),
    'stream': lambda: ''.join(llm.generate_stream('Rules', 'Question')),
    'picture': lambda: llm.generate_vision('Rules', 'Question', b'image'),
}


@pytest.mark.parametrize('call', CALLS)
def test_refused_seed_is_left_out_and_the_question_is_answered(gateway, call):
    gateway.refuses('seed')
    assert CALLS[call]() == 'An answer.'
    refused, accepted = gateway.requests
    assert refused.pop('seed') == settings.llm_seed
    assert accepted == refused  # nothing else changed


@pytest.mark.parametrize('body, status', [(HARBOR, 400), (OPENAI, 400), (PYDANTIC, 422)])
def test_refusals_are_understood_from_different_servers(gateway, body, status):
    gateway.refuses('seed', body=body, status=status)
    assert llm.generate('Rules', 'Question') == 'An answer.'


def test_a_refusal_is_remembered_for_that_model_only(gateway, monkeypatch):
    gateway.refuses('seed')
    for call in CALLS.values():
        call()
    assert ['seed' in r for r in gateway.requests] == [True, False, False, False]
    monkeypatch.setattr(settings, 'vllm_model_name', 'other')
    gateway.refuse = lambda payload: None
    llm.generate('Rules', 'Question')
    assert 'seed' in gateway.requests[-1]


def test_settings_refused_together_or_one_at_a_time_are_all_left_out(gateway):
    gateway.refuses('seed', 'temperature')
    assert llm.generate('Rules', 'Question') == 'An answer.'
    assert len(gateway.requests) == 2

    accepted_settings._refused.clear()
    gateway.requests.clear()
    gateway.refuse = lambda p: next(((400, HARBOR % n) for n in ('temperature', 'seed') if n in p), None)
    assert llm.generate('Rules', 'Question') == 'An answer.'
    assert len(gateway.requests) == 3
    assert not {'seed', 'temperature'} & set(gateway.requests[-1])


def test_a_refused_token_limit_is_renamed_never_dropped(gateway):
    gateway.refuses('max_tokens', body=OPENAI)
    assert llm.generate('Rules', 'Question', max_tokens=777) == 'An answer.'
    assert llm.generate('Rules', 'Question', max_tokens=555) == 'An answer.'
    assert [(r.get('max_tokens'), r.get('max_completion_tokens')) for r in gateway.requests] == [
        (777, None), (None, 777), (None, 555)]


def test_a_token_limit_that_is_too_large_is_reported_not_worked_around(gateway):
    gateway.refuse = lambda p: (400, '{"error":{"message":"max_tokens is too large: 99999. This model supports at most 4096."}}')
    with pytest.raises(llm.LLMError, match='too large'):
        llm.generate('Rules', 'Question', max_tokens=99999)
    assert len(gateway.requests) == 1


def test_only_the_refused_temperature_is_left_out(gateway):
    gateway.refuse = lambda p: (400, '{"error":{"message":"temperature must be at most 1"}}') if p.get('temperature', 0) > 1 else None
    llm.generate('Rules', 'Question', temperature=1.5)
    llm.generate('Rules', 'Question', temperature=0.7)
    assert [r.get('temperature') for r in gateway.requests] == [1.5, None, 0.7]


def test_other_errors_are_reported_and_nothing_is_remembered(gateway):
    gateway.refuse = lambda p: (400, '{"error":{"message":"No such model"}}')
    with pytest.raises(llm.LLMError, match='No such model'):
        llm.generate('Rules', 'Question')
    assert len(gateway.requests) == 1

    # The message mentions a setting, but leaving it out doesn't help.
    gateway.requests.clear()
    gateway.refuse = lambda p: (400, '{"error":{"message":"Bad request near seed"}}')
    with pytest.raises(llm.LLMError, match='near seed'):
        llm.generate('Rules', 'Question')
    assert len(gateway.requests) == 2
    gateway.refuse = lambda p: None
    llm.generate('Rules', 'Question')
    assert 'seed' in gateway.requests[-1]


def test_a_server_fault_is_not_mistaken_for_a_refusal(gateway):
    gateway.refuses('seed', status=500)
    with pytest.raises(llm.LLMError, match='500'):
        llm.generate('Rules', 'Question')
    assert len(gateway.requests) == 1


def test_a_chosen_thinking_level_is_not_dropped_silently(gateway, monkeypatch):
    monkeypatch.setattr(settings, 'llm_reasoning_effort', 'low')
    gateway.refuses('reasoning_effort')
    with pytest.raises(llm.LLMError, match='Thinking level'):
        llm.generate('Rules', 'Question')
    assert len(gateway.requests) == 1


def test_a_simple_step_asks_for_little_thinking_only_if_nobody_chose_a_level(gateway, monkeypatch):
    llm.generate('s', 'u', brief=True)
    llm.generate('s', 'u')
    monkeypatch.setattr(settings, 'llm_reasoning_effort', 'medium')
    llm.generate('s', 'u', brief=True)
    assert [r.get('reasoning_effort') for r in gateway.requests] == ['low', None, 'medium']


def test_a_model_without_thinking_levels_still_does_simple_steps(gateway, monkeypatch):
    gateway.refuses('reasoning_effort', body=OPENAI)
    assert llm.generate('s', 'u', brief=True) == 'An answer.'
    assert llm.generate('s', 'u', brief=True) == 'An answer.'
    assert ['reasoning_effort' in r for r in gateway.requests] == [True, False, False], 'it asks only once'
    monkeypatch.setattr(settings, 'llm_reasoning_effort', 'low')
    with pytest.raises(llm.LLMError, match='reasoning_effort'):
        llm.generate('s', 'u', brief=True)


def test_the_sql_thinking_hint_is_left_out_but_an_explicit_choice_is_not(gateway):
    gateway.refuses('chat_template_kwargs')
    ask = [{'role': 'user', 'content': 'Question'}]
    assert llm._call_llm(ask, 'chosen', 0.0, 100, thinking=True) == 'An answer.'
    assert ['chat_template_kwargs' in r for r in gateway.requests] == [True, False]

    # Having learned that must not quietly undo what an administrator chose.
    gateway.requests.clear()
    with pytest.raises(llm.LLMError, match='Reasoning'):
        llm.generate('Rules', 'Question', reasoning_mode='disabled')
    assert [r['chat_template_kwargs'] for r in gateway.requests] == [{'enable_thinking': False}]


def test_stop_prevents_the_second_request(gateway):
    stopped = threading.Event()

    def refuse(payload):
        stopped.set()
        return 400, HARBOR % 'seed'
    gateway.refuse = refuse
    token = llm._cancelled.set(stopped)
    try:
        with pytest.raises(llm.LLMError, match='cancelled'):
            llm.generate('Rules', 'Question')
    finally:
        llm._cancelled.reset(token)
    assert len(gateway.requests) == 1


@pytest.fixture
def admin():
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    client.cookies.set('sauron_session', TOKEN)
    return client


def test_the_test_button_asks_the_chosen_model_a_question(gateway, admin, monkeypatch):
    # The form is tested before it is saved, so saved values must not be used.
    monkeypatch.setattr(settings, 'vllm_base_url', 'http://127.0.0.1:9/v1')
    monkeypatch.setattr(settings, 'vllm_model_name', 'saved')
    gateway.refuses('seed')
    reply = admin.post('/admin/api/settings/test-llm', data={'vllm_base_url': gateway.url, 'vllm_model_name': 'chosen'})
    assert 'status-ok' in reply.text
    assert 'chosen answered' in reply.text
    assert 'seed' in reply.text
    assert {r['model'] for r in gateway.requests} == {'chosen'}


def test_the_test_button_accepts_a_model_still_thinking_at_the_limit(gateway, admin):
    gateway.refuse = lambda p: (200, json.dumps({'choices': [{'message': {'content': ''}, 'finish_reason': 'length'}]}))
    assert 'status-ok' in admin.post('/admin/api/settings/test-llm').text


@pytest.mark.parametrize('status, body', [
    (400, '{"error":{"message":"No such <b>model</b>"}}'),
    (200, '{"error":{"message":"No such <b>model</b>"}}'),
])
def test_the_test_button_shows_why_a_model_fails(gateway, admin, status, body):
    gateway.refuse = lambda p: (status, body)
    reply = admin.post('/admin/api/settings/test-llm').text
    assert 'status-err' in reply and 'No such' in reply
    assert '<b>' not in reply


def test_the_test_button_includes_the_chosen_reasoning(gateway, admin, monkeypatch):
    monkeypatch.setattr(settings, 'llm_answer_thinking', 'enabled')
    gateway.refuses('chat_template_kwargs')
    reply = admin.post('/admin/api/settings/test-llm').text
    assert 'status-err' in reply and 'Reasoning' in reply


def test_refreshing_the_model_list_keeps_the_chosen_model(gateway, admin):
    reply = admin.post('/admin/api/settings/list-llm-models', data={'vllm_model_name': 'chosen'}).text
    assert '<option value="chosen" selected>' in reply
    assert reply.count('selected') == 1
    assert '<b>' not in reply


def test_the_settings_page_sends_the_chosen_model_with_both_buttons(gateway, admin):
    page = admin.get('/admin/settings/models').text
    for action in ('test-llm', 'list-llm-models'):
        button = next(line for line in page.splitlines() if f'settings/{action}"' in line)
        assert '#vllm_model_name' in button
