"""Seeing the model's text while it is written, without changing the answer that comes back."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from src.config import settings
from src.generation import llm_client
from src.generation.http_deadline import post_json


def piece(content=None, finish=None, **delta):
    return {"choices": [{"index": 0, "delta": {**({"content": content} if content is not None else {}), **delta},
                         "finish_reason": finish}]}


@pytest.fixture
def server(monkeypatch):
    """A model server. Each request takes the next script: events to stream, or a dict to send whole."""
    scripts, received, closed = [], [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            script = scripts.pop(0)
            whole = isinstance(script, dict)
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if whole else "text/event-stream; charset=utf-8")
            self.end_headers()
            try:
                if whole:
                    self.wfile.write(json.dumps(script).encode())
                    return
                for event in script:
                    if isinstance(event, float):
                        time.sleep(event)
                        continue
                    line = event if isinstance(event, str) else "data: " + json.dumps(event, ensure_ascii=False)
                    self.wfile.write(line.encode() + b"\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                closed.set()
    peer = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(settings, "vllm_base_url", f"http://127.0.0.1:{peer.server_port}")
    monkeypatch.setattr(settings, "vllm_model_name", "m")
    peer.scripts, peer.received, peer.closed = scripts, received, closed
    yield peer
    peer.shutdown()
    peer.server_close()
    thread.join(timeout=2)


def test_text_is_seen_as_it_is_written_and_returned_whole(server):
    server.scripts.append([": keep-alive", piece("", role="assistant"), piece("Links use "), 0.4, piece("BFD — é."),
                           piece(finish="stop"), {"choices": [], "usage": {"completion_tokens": 4}}, "data: [DONE]"])
    seen = []
    answer = llm_client.generate("s", "u", on_text=lambda text: seen.append((text, time.monotonic())))
    assert answer == "Links use BFD — é."
    assert [text for text, _ in seen] == [None, "Links use ", "BFD — é."]
    assert seen[2][1] - seen[1][1] > 0.2, "The first words must arrive before the last ones are written"
    assert server.received[0]["stream"] is True


def test_nothing_is_streamed_unless_someone_is_watching(server):
    server.scripts.append({"choices": [{"message": {"content": "Whole."}, "finish_reason": "stop"}]})
    assert llm_client.generate("s", "u") == "Whole."
    assert "stream" not in server.received[0]


def test_a_server_that_does_not_stream_still_answers(server):
    server.scripts.append({"choices": [{"message": {"content": "Whole."}, "finish_reason": "stop"}]})
    seen = []
    assert llm_client.generate("s", "u", on_text=seen.append) == "Whole."
    assert seen == [None]


def test_the_models_thoughts_are_never_shown(server):
    server.scripts.append([piece(reasoning_content="secret plan"), piece("<thi"), piece("nk>hidden</th"), piece("ink>Shown."),
                           piece(finish="stop"), "data: [DONE]"])
    seen = []
    assert llm_client.generate("s", "u", on_text=seen.append) == "Shown."
    assert seen == [None, "Shown."]


def test_a_dropped_stream_is_asked_again_and_the_reader_is_told(server):
    server.scripts += [[piece("Half an ans")], [piece("The answer."), piece(finish="stop"), "data: [DONE]"]]
    seen = []
    assert llm_client.generate("s", "u", on_text=seen.append) == "The answer."
    assert seen == [None, "Half an ans", None, "The answer."]


def test_running_out_of_room_is_never_a_finished_answer(server, monkeypatch):
    monkeypatch.setattr(settings, "llm_reasoning_effort", "low")
    server.scripts.append([piece("Step 1. Turn off"), piece(finish="length"), "data: [DONE]"])
    with pytest.raises(llm_client.LLMOutputLimitError):
        llm_client.generate("s", "u", max_tokens=settings.llm_max_output_tokens, on_text=lambda text: None)


def test_a_simple_step_that_ran_out_of_room_is_not_asked_the_same_again(server):
    server.scripts.extend([[piece("Step 1. Turn off"), piece(finish="length"), "data: [DONE]"]] * 3)
    with pytest.raises(llm_client.LLMOutputLimitError):
        llm_client.generate("s", "u", max_tokens=settings.llm_max_output_tokens, brief=True, on_text=lambda text: None)
    assert len(server.scripts) == 2


def test_an_error_in_the_middle_is_an_error(server):
    server.scripts.append([piece("Half"), {"error": {"message": "overloaded"}}])
    with pytest.raises(RuntimeError):
        llm_client.generate("s", "u", on_text=lambda text: None)


def test_a_slow_trickle_does_not_outlast_the_deadline(server):
    server.scripts.append([item for _ in range(100) for item in (piece("x"), 0.02)])
    started = time.monotonic()
    with pytest.raises(requests.Timeout):
        post_json(f"{settings.vllm_base_url}/chat/completions", json={}, headers={}, timeout=0.2, verify=True,
                  on_delta=lambda delta: None)
    assert time.monotonic() - started < 1
    assert server.closed.wait(2), "The model must not go on writing for nobody"


def test_stopping_ends_the_text_that_is_being_written(server):
    server.scripts.append([item for _ in range(100) for item in (piece(reasoning_content="hmm"), 0.02)])
    stopped = threading.Event()
    token = llm_client._cancelled.set(stopped)
    threading.Timer(0.2, stopped.set).start()
    started = time.monotonic()
    try:
        with pytest.raises(llm_client.LLMError, match="cancelled"):
            llm_client.generate("s", "u", on_text=lambda text: None)
    finally:
        llm_client._cancelled.reset(token)
    assert time.monotonic() - started < 1.5
    assert server.closed.wait(2)
