"""What the knowledge graph step actually sends to the model server."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from src.config import settings
from src.generation import accepted_settings
from src.knowledge import graph_rag


@pytest.fixture
def model_server(monkeypatch):
    requests, refuse = [], set()
    monkeypatch.setattr(accepted_settings, '_refused', {})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(SimpleNamespace(headers=self.headers, body=body))
            reply = json.dumps({'id': 'x', 'object': 'chat.completion', 'created': 1, 'model': 'synthetic',
                'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                    'role': 'assistant', 'content': 'entity<|#|>Router A<|#|>device<|#|>A router.'}}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}}).encode()
            refused = refuse & set(body)
            if refused:
                reply = json.dumps({'error': {'message': f'Unsupported options: {", ".join(refused)}'}}).encode()
            self.send_response(400 if refused else 200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, 'vllm_base_url', f'http://127.0.0.1:{server.server_port}/v1')
    monkeypatch.setattr(settings, 'vllm_model_name', 'synthetic')
    yield SimpleNamespace(requests=requests, refuse=refuse)
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize('key, expected', [('', None), ('real-key', 'Bearer real-key')])
async def test_graph_step_only_sends_a_configured_key(model_server, monkeypatch, key, expected):
    monkeypatch.setattr(settings, 'vllm_api_key', key)
    await graph_rag._llm_func('Synthetic text')
    assert model_server.requests[0].headers.get('Authorization') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('level, expected', [('default', None), ('low', 'low')])
async def test_graph_step_uses_the_thinking_level(model_server, monkeypatch, level, expected):
    monkeypatch.setattr(settings, 'llm_reasoning_effort', level)
    await graph_rag._llm_func('Synthetic text')
    assert model_server.requests[0].body.get('reasoning_effort') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('name, renamed', [('chat_template_kwargs', None), ('max_tokens', 'max_completion_tokens')])
async def test_graph_step_carries_on_without_a_refused_setting(model_server, monkeypatch, name, renamed):
    monkeypatch.setattr(settings, 'llm_reasoning_adapter', 'vllm_template')
    monkeypatch.setattr(settings, 'kg_llm_disable_thinking', True)
    model_server.refuse.add(name)
    for _ in range(2):
        assert 'Router A' in await graph_rag._llm_func('Synthetic text', max_tokens=50)
    # Refused once, then remembered.
    assert [name in r.body for r in model_server.requests] == [True, False, False]
    if renamed:
        assert model_server.requests[-1].body[renamed] == 50


@pytest.mark.asyncio
async def test_graph_step_reports_other_errors(model_server):
    model_server.refuse.add('messages')
    with pytest.raises(Exception, match='messages'):
        await graph_rag._llm_func('Synthetic text')
    assert len(model_server.requests) == 1
