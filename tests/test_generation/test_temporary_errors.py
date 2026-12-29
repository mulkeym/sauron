"""A model server that is briefly busy or restarting should not fail a question."""
import threading
import time

import pytest
import requests

from src.config import settings
from src.generation import llm_client as llm
from tests.test_generation.test_refused_settings import CALLS, HARBOR, admin, gateway  # noqa: F401


def busy(gateway, times, status=503, body='{"error":{"message":"Loading model"}}'):
    left = [None] * times
    gateway.refuse = lambda payload: (left.pop(), (status, body))[1] if left else None


@pytest.mark.parametrize('call', CALLS)
@pytest.mark.parametrize('status', [429, 502, 503, 529])
def test_a_busy_server_is_asked_again(gateway, call, status):
    busy(gateway, 2, status)
    assert CALLS[call]() == 'An answer.'
    assert len(gateway.requests) == 3
    assert gateway.requests[0] == gateway.requests[2]


def test_a_dropped_connection_is_asked_again(gateway, monkeypatch):
    real, drops = llm.post_json, [None, None]

    def post(*args, **kwargs):
        if drops:
            drops.pop()
            raise requests.ConnectionError('Server disconnected')
        return real(*args, **kwargs)
    monkeypatch.setattr(llm, 'post_json', post)
    assert llm.generate('Rules', 'Question') == 'An answer.'


def test_a_server_that_stays_busy_is_reported_as_temporary(gateway):
    busy(gateway, 99)
    with pytest.raises(llm.LLMConnectionError, match='Loading model'):
        llm.generate('Rules', 'Question')
    assert len(gateway.requests) == 4


@pytest.mark.parametrize('status', [400, 401, 404, 500, 504])
def test_lasting_errors_are_not_repeated(gateway, status):
    busy(gateway, 99, status)
    with pytest.raises(llm.LLMError):
        llm.generate('Rules', 'Question')
    assert len(gateway.requests) == 1


def test_a_refused_setting_and_a_busy_server_can_happen_together(gateway):
    replies = [(503, '{}'), (400, HARBOR % 'seed'), (503, '{}')]
    gateway.refuse = lambda payload: replies.pop(0) if replies else None
    assert llm.generate('Rules', 'Question') == 'An answer.'
    assert 'seed' not in gateway.requests[-1]


def test_waiting_never_goes_past_the_time_limit(gateway, monkeypatch):
    monkeypatch.setattr(llm, 'RETRY_DELAYS', (30, 30, 30))
    monkeypatch.setattr(llm.settings, 'vllm_request_timeout', 5)
    busy(gateway, 99)
    started = time.monotonic()
    with pytest.raises(llm.LLMConnectionError):
        llm.generate('Rules', 'Question')
    assert time.monotonic() - started < 3


def test_the_servers_own_waiting_time_is_respected(gateway, monkeypatch):
    waits = []
    monkeypatch.setattr(llm.time, 'sleep', waits.append)
    monkeypatch.setattr(llm, 'RETRY_DELAYS', (1, 1, 1))
    gateway.headers = {'Retry-After': '7'}
    busy(gateway, 1, 429)
    assert llm.generate('Rules', 'Question') == 'An answer.'
    assert waits == [7]


def test_stop_ends_the_wait_at_once(gateway, monkeypatch):
    monkeypatch.setattr(llm, 'RETRY_DELAYS', (30, 30, 30))
    stopped = threading.Event()
    busy(gateway, 99)
    token = llm._cancelled.set(stopped)
    threading.Timer(0.3, stopped.set).start()
    started = time.monotonic()
    try:
        with pytest.raises(llm.LLMError, match='cancelled'):
            llm.generate('Rules', 'Question')
    finally:
        llm._cancelled.reset(token)
    assert time.monotonic() - started < 5
    assert len(gateway.requests) == 1


def test_the_test_button_reports_a_busy_server_straight_away(gateway, admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(llm, 'RETRY_DELAYS', (30, 30, 30))
    busy(gateway, 99)
    assert 'Loading model' in admin.post('/admin/api/settings/test-llm').text
    assert len(gateway.requests) == 1


CUT_OFF = (200, '{"choices":[{"message":{"content":"half an ans"},"finish_reason":"length"}]}')


def test_a_step_that_runs_out_of_room_gets_the_full_output_limit(gateway):
    """Models that think first can pass a short step's limit before they reply."""
    gateway.refuse = lambda p: CUT_OFF if p['max_tokens'] < llm.settings.llm_max_output_tokens else None
    assert llm.generate('Rules', 'Question', max_tokens=1024) == 'An answer.'
    assert [r['max_tokens'] for r in gateway.requests] == [1024, llm.settings.llm_max_output_tokens]
    gateway.requests.clear()
    assert llm.generate('Rules', 'Question', thinking=True) == 'An answer.'
    assert [r['max_tokens'] for r in gateway.requests] == [
        llm.settings.sql_thinking_max_tokens, llm.settings.llm_max_output_tokens]


def test_an_answer_that_never_fits_is_an_error_not_a_partial_answer(gateway):
    gateway.refuse = lambda p: CUT_OFF
    with pytest.raises(llm.LLMOutputLimitError, match='output token budget exhausted'):
        llm.generate('Rules', 'Question')
    full = llm.settings.llm_max_output_tokens
    assert [(r['max_tokens'], r.get('reasoning_effort')) for r in gateway.requests] == [
        (2048, None), (full, None), (full, 'low')]


@pytest.mark.parametrize('level', ['default', 'medium', 'high'])
def test_a_model_that_thinks_until_its_limit_is_asked_to_think_less(gateway, monkeypatch, level):
    """Some models now and then think without end. The same question works at a lower level."""
    monkeypatch.setattr(settings, 'llm_reasoning_effort', level)
    gateway.refuse = lambda p: None if p.get('reasoning_effort') == 'low' else CUT_OFF
    full = settings.llm_max_output_tokens
    assert llm.generate('Rules', 'Question', max_tokens=full) == 'An answer.'
    assert [(r['max_tokens'], r.get('reasoning_effort')) for r in gateway.requests] == [
        (full, None if level == 'default' else level), (full, 'low')]


@pytest.mark.parametrize('level, mode', [('low', None), ('default', 'disabled')])
def test_a_model_already_thinking_little_is_not_asked_again(gateway, monkeypatch, level, mode):
    monkeypatch.setattr(settings, 'llm_reasoning_effort', level)
    gateway.refuse = lambda p: CUT_OFF
    with pytest.raises(llm.LLMOutputLimitError):
        llm.generate('Rules', 'Question', max_tokens=settings.llm_max_output_tokens, reasoning_mode=mode)
    assert len(gateway.requests) == 1


def test_a_model_without_thinking_levels_still_reports_the_real_problem(gateway):
    """The administrator chose no level, so its refusal is not the error to show."""
    def refuse(payload):
        return (400, HARBOR.replace('%s', 'reasoning_effort')) if 'reasoning_effort' in payload else CUT_OFF
    gateway.refuse = refuse
    with pytest.raises(llm.LLMOutputLimitError, match='Thinking level.*Low'):
        llm.generate('Rules', 'Question', max_tokens=settings.llm_max_output_tokens)
    assert len(gateway.requests) == 2


def test_a_yes_or_no_step_keeps_its_short_limit(gateway):
    gateway.refuse = lambda p: CUT_OFF
    with pytest.raises(llm.LLMOutputLimitError):
        llm.generate('Rules', 'Question', max_tokens=4, extend=False)
    assert len(gateway.requests) == 1


def test_a_step_known_to_be_long_starts_with_the_full_output_limit(gateway):
    """It used to write up to the short limit first, for nothing."""
    gateway.refuse = lambda p: CUT_OFF if p['max_tokens'] < llm.settings.llm_max_output_tokens else None
    assert llm.generate('Rules', 'Question', max_tokens=4096, full_first=True) == 'An answer.'
    assert [r['max_tokens'] for r in gateway.requests] == [llm.settings.llm_max_output_tokens]


def test_a_model_with_less_room_is_then_asked_for_the_short_limit(gateway):
    gateway.refuse = lambda p: (400, '{"error":"maximum context length exceeded"}') if p['max_tokens'] > 4096 else None
    assert llm.generate('Rules', 'Question', max_tokens=4096, full_first=True) == 'An answer.'
    assert [r['max_tokens'] for r in gateway.requests] == [llm.settings.llm_max_output_tokens, 4096]


def test_a_long_step_that_never_fits_is_not_tried_with_less(gateway):
    gateway.refuse = lambda p: CUT_OFF
    with pytest.raises(llm.LLMOutputLimitError):
        llm.generate('Rules', 'Question', max_tokens=4096, full_first=True)
    assert {r['max_tokens'] for r in gateway.requests} == {llm.settings.llm_max_output_tokens}


def test_a_busy_server_is_not_taken_for_one_with_less_room(gateway, monkeypatch):
    monkeypatch.setattr(llm, 'RETRY_DELAYS', (0,))
    busy(gateway, 99)
    with pytest.raises(llm.LLMConnectionError):
        llm.generate('Rules', 'Question', max_tokens=4096, full_first=True)
    assert {r['max_tokens'] for r in gateway.requests} == {llm.settings.llm_max_output_tokens}
