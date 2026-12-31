import asyncio
import json
import logging
import re
import threading
import uuid
import time
from contextlib import contextmanager
from contextvars import ContextVar

import requests

from src.config import settings
from src.generation import model_health
from src.generation.accepted_settings import OPTIONAL, THINKING_HINT, AcceptedSettings, left_out
from src.generation.http_deadline import post_json

logger = logging.getLogger(__name__)

_llm_session_id: ContextVar[str | None] = ContextVar("llm_session_id", default=None)
_llm_agent_id: ContextVar[str | None] = ContextVar("llm_agent_id", default=None)
_cancelled: ContextVar[threading.Event | None] = ContextVar("llm_cancelled", default=None)

_SESSION_HEADER_PRECEDENCE = (
    "x-switchyard-session-id",
    "x-session-id",
    "session-id",
    "x-openwebui-chat-id",
)
_AGENT_HEADER_PRECEDENCE = (
    "x-switchyard-agent-id",
    "x-openwebui-user-id",
)


def _header_map(headers) -> dict[str, str]:
    if not headers:
        return {}
    try:
        items = headers.items()
    except Exception:
        return {}
    out = {}
    for key, value in items:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            out[str(key).lower()] = text
    return out


def resolve_llm_identity(*, headers=None, agent_id: str | None = None,
                         session_id: str | None = None) -> tuple[str, str | None]:
    """Resolve Switchyard session + agent ids from inbound headers and caller identity."""
    h = _header_map(headers)
    sid = (session_id or "").strip() or None
    if not sid:
        for key in _SESSION_HEADER_PRECEDENCE:
            if h.get(key):
                sid = h[key]
                break
    if not sid:
        sid = str(uuid.uuid4())
    aid = None
    for key in _AGENT_HEADER_PRECEDENCE:
        if h.get(key):
            aid = h[key]
            break
    if not aid:
        aid = (agent_id or "").strip() or None
    return sid, aid


@contextmanager
def llm_session(*, headers=None, agent_id: str | None = None, session_id: str | None = None):
    """Bind session/agent ids for every LLM HTTP call in this task (and to_thread)."""
    sid, aid = resolve_llm_identity(
        headers=headers, agent_id=agent_id, session_id=session_id,
    )
    t_session = _llm_session_id.set(sid)
    t_agent = _llm_agent_id.set(aid)
    try:
        yield sid
    finally:
        # Starlette iterates sync StreamingResponse generators with one
        # next() per thread, each in a fresh copy_context(). reset() then
        # raises ValueError; the bind is already gone with that copy.
        for token, var in ((t_session, _llm_session_id), (t_agent, _llm_agent_id)):
            try:
                var.reset(token)
            except ValueError:
                pass


@contextmanager
def stop_model_calls_on_cancel():
    """Refuse new model calls for this request once its task is cancelled.

    A step running in a worker thread can't be interrupted. Without this it
    would go on to make its remaining calls for an answer nobody is waiting for.
    """
    cancelled = threading.Event()
    token = _cancelled.set(cancelled)
    try:
        yield
    except asyncio.CancelledError:
        cancelled.set()
        raise
    finally:
        _cancelled.reset(token)


def outbound_llm_headers() -> dict[str, str]:
    """Headers to attach on a bound LLM call. Empty when no session is active."""
    sid = _llm_session_id.get()
    if not sid:
        return {}
    headers = {
        "x-switchyard-session-id": sid,
        "x-switchyard-request-id": str(uuid.uuid4()),
    }
    aid = _llm_agent_id.get()
    if aid:
        headers["x-switchyard-agent-id"] = aid
    return headers


def _request_headers() -> dict[str, str]:
    headers = outbound_llm_headers()
    if settings.vllm_api_key:
        headers["Authorization"] = f"Bearer {settings.vllm_api_key}"
    return headers


class LLMError(RuntimeError):
    """Base class for LLM call failures."""


class LLMTimeoutError(LLMError):
    """The buffered LLM request exceeded its whole-response deadline.
    A deadline failure is not automatically retried."""


class LLMOutputLimitError(LLMError):
    """The model used its whole output allowance before finishing."""


class LLMConnectionError(LLMError):
    """Could not reach the LLM endpoint. Transient — worth retrying."""


# Replies from a server that is busy or restarting. A 504 is not one of them: the
# model was already too slow once, and asking again would double the wait.
TEMPORARY_STATUS = {429, 502, 503, 529}
RETRY_DELAYS = (1, 3, 8)  # seconds before each further attempt


# OpenAI reasoning models (o-series, gpt-5 family) speak a stricter dialect of the
# chat-completions API than vLLM/Gemma or the standard gpt-4* chat models:
#   - the token budget field is `max_completion_tokens`, not `max_tokens`
#   - only the default `temperature` (1) is accepted; any other value 400s
# We also drop `seed` for them: it isn't honoured at the fixed reasoning temperature
# and risks an "unsupported parameter" 400 on some of these models.
_REASONING_MODEL_RE = re.compile(r"^(o\d|gpt-5)", re.IGNORECASE)


def _is_reasoning_model(model: str) -> bool:
    return bool(_REASONING_MODEL_RE.match((model or "").strip()))


def _is_openai_endpoint(base_url: str) -> bool:
    """True for the hosted OpenAI API. `chat_template_kwargs` is a vLLM-only
    extension that OpenAI rejects on every model, so it must never be sent here."""
    from urllib.parse import urlsplit
    return urlsplit(base_url or "").hostname == "api.openai.com"


def _build_payload(messages: list, model: str, temperature: float, max_tokens: int,
                   *, thinking: bool = False, stream: bool = False, reasoning_mode: str | None = None,
                   base_url: str | None = None, effort: str | None = None) -> dict:
    """Build a chat-completions payload adapted to the target model/endpoint.

    Standard models (gpt-4*, vLLM/Gemma) keep the historical fields. Reasoning
    models get `max_completion_tokens` and no `temperature`/`seed`. Explicit reasoning uses verified OpenRouter metadata or an operator-selected
    vLLM template adapter. Provider-default requests omit reasoning controls.
    """
    payload = {"model": model, "messages": messages}
    if stream:
        payload["stream"] = True

    if _is_reasoning_model(model):
        payload["max_completion_tokens"] = max_tokens
    else:
        payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens
        payload["seed"] = settings.llm_seed
    effort = effort or settings.llm_reasoning_effort
    if effort != "default":
        payload["reasoning_effort"] = effort

    from src.generation.reasoning import reasoning_parameters, ReasoningConfigurationError
    if reasoning_mode not in {None, "default", "enabled", "disabled"}:
        raise LLMError("Invalid reasoning mode")
    if reasoning_mode in {"enabled", "disabled"} or thinking:
        try:
            payload.update(reasoning_parameters(reasoning_mode != "disabled", model=model, base_url=base_url))
        except ReasoningConfigurationError as exc:
            if reasoning_mode in {"enabled", "disabled"}:
                raise LLMError(str(exc)) from exc
            # The historical SQL hint was best effort. Do not invent a request
            # extension or break SQL on endpoints with no verified support.
            logger.warning("SQL thinking hint omitted: %s", exc)

    return payload


def _wait_to_retry(delays, deadline: float, asked: str | None = None) -> bool:
    """Wait before the next attempt. False if there is none, or no time left for it.
    ``asked`` is the server's own Retry-After, used when it is the longer wait."""
    delay = next(delays, None)
    if delay is None:
        return False
    try:
        delay = max(delay, float(asked))
    except (TypeError, ValueError):
        pass
    if time.monotonic() + delay >= deadline:
        return False
    logger.warning("Model server is busy or unreachable; asking again in %ss", delay)
    cancelled = _cancelled.get()
    if cancelled is None:
        time.sleep(delay)
    elif cancelled.wait(delay):
        raise LLMError("The request was cancelled")
    return True


def _send_accepted(payload: dict, send, *, deadline: float, base_url: str | None = None, optional=OPTIONAL,
                   retry: bool = True):
    """Send a request, asking again without any optional setting the model refuses,
    and after a short wait if the server is only busy. Any other error is raised as it came."""
    request = AcceptedSettings(payload, model=payload["model"], base_url=base_url, optional=optional)
    delays = iter(RETRY_DELAYS if retry else ())
    while True:
        try:
            resp = send(request.payload)
            resp.raise_for_status()
        except requests.HTTPError as e:
            refusal = e.response
            if refusal is None:
                raise
            if request.leave_out(refusal.status_code, refusal.text):
                continue
            if refusal.status_code not in TEMPORARY_STATUS or not _wait_to_retry(
                    delays, deadline, refusal.headers.get("Retry-After")):
                raise
            continue
        except requests.Timeout:  # a connect timeout is also a ConnectionError
            raise
        except requests.ConnectionError:
            if not _wait_to_retry(delays, deadline):
                raise
            continue
        request.remember()
        return resp


def _http_error(error: requests.HTTPError, payload: dict, label: str) -> LLMError:
    """A server that stayed busy counts as unreachable, so callers may try again later."""
    kind = LLMConnectionError if error.response is not None and error.response.status_code in TEMPORARY_STATUS else LLMError
    return kind(f"{label}: {_http_error_detail(error, payload)}")


def _http_error_detail(error: requests.HTTPError, payload: dict) -> str:
    """The server's own explanation. For OpenAI a 400 names the exact offending
    parameter, which the bare HTTPError status line omits."""
    body = error.response.text[:500] if error.response is not None else ""
    detail = f"{error}" + (f"; body: {body}" if body else "")
    for field, label in (("reasoning_effort", "Thinking level"), ("chat_template_kwargs", "Reasoning (thinking)")):
        if field in payload and field in body:
            detail += f". Set {label} to Provider default in Settings > Models, or choose another model."
    return detail


def check_model(base_url: str, api_key: str, model: str) -> list[str]:
    """Ask a model for one word, the same way a question would.

    Returns the names of the settings left out for it. Raises LLMError if questions
    would fail too. Reaching the token limit counts as working: some models are
    still thinking by then.
    """
    payload = _build_payload([{"role": "user", "content": "Reply with the word ready."}], model, 0.0, 64,
                             reasoning_mode=settings.llm_answer_thinking, base_url=base_url)
    timeout = min(60, settings.vllm_request_timeout)
    try:
        resp = _send_accepted(payload, lambda accepted: post_json(
            f"{base_url}/chat/completions", json=accepted, timeout=timeout, verify=settings.ssl_verify,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        ), deadline=time.monotonic() + timeout, base_url=base_url, retry=False)
        response = resp.json()
    except requests.Timeout:
        raise LLMTimeoutError(f"No answer within {timeout} seconds") from None
    except requests.HTTPError as e:
        raise LLMError(_http_error_detail(e, payload)) from e
    except requests.exceptions.JSONDecodeError as e:
        raise LLMError("The server's reply was not valid JSON") from e
    except requests.RequestException as e:
        raise LLMConnectionError(str(e)) from e
    if not isinstance(response, dict) or response.get("error") or not response.get("choices"):
        raise LLMError(f"The server returned no answer: {str(response)[:500]}")
    return left_out(model, base_url)


def _call_llm(messages: list, model: str, temperature: float, max_tokens: int,
              *, thinking: bool = False, reasoning_mode: str | None = None, effort: str | None = None,
              hints: tuple = (), on_text=None) -> str:
    """Call the configured endpoint. ``thinking`` is the legacy SQL hint;
    explicit answer ``reasoning_mode`` uses the caller's unchanged token budget.
    ``effort`` replaces the configured thinking level for this call. ``hints`` names
    further settings that are left out if the model refuses them. ``on_text`` is given
    the text while it is written, and None whenever the model starts over."""
    if thinking:
        max_tokens = max(max_tokens, settings.sql_thinking_max_tokens)
    logger.info(f"LLM call: model={model}, temperature={temperature}, max_tokens={max_tokens}, thinking={thinking}, answer_reasoning={reasoning_mode or 'default'}")

    payload = _build_payload(messages, model, temperature, max_tokens, thinking=thinking, reasoning_mode=reasoning_mode,
                             effort=effort, stream=on_text is not None)

    headers = _request_headers()

    started = time.monotonic()
    deadline = started + settings.vllm_request_timeout
    call_id = uuid.uuid4().hex[:10]
    logger.info("Model request %s started; total deadline=%ss", call_id, settings.vllm_request_timeout)

    cancelled = _cancelled.get()

    def stop_if_cancelled():
        if cancelled is not None and cancelled.is_set():
            raise LLMError("The request was cancelled")

    def watch() -> dict:
        """How to follow one attempt while it is written."""
        if on_text is None:
            return {}
        from src.generation.reasoning import FinalTextFilter
        final_channel = FinalTextFilter()
        on_text(None)

        def on_delta(delta):
            stop_if_cancelled()
            content = delta.get("content")
            visible = final_channel.feed(content) if isinstance(content, str) else ""
            if visible:
                on_text(visible)
        return {"on_delta": on_delta}

    def send(accepted):
        for attempt in range(2):
            stop_if_cancelled()
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise requests.Timeout()
                return post_json(
                    f'{settings.vllm_base_url}/chat/completions',
                    json=accepted,
                    headers=headers,
                    timeout=remaining,
                    verify=settings.ssl_verify,
                    **watch(),
                )
            except requests.exceptions.ChunkedEncodingError as e:
                # The provider closed an incomplete HTTP response. Discard it;
                # retry the same request once, never parse partial model output.
                if attempt:
                    raise LLMConnectionError("LLM response ended prematurely after one transport retry") from e
                logger.warning("LLM response ended prematurely; retrying transport once")

    try:
        # Without an explicit choice, a thinking control is only the SQL hint.
        explicit = reasoning_mode in {"enabled", "disabled"}
        resp = _send_accepted(payload, send, deadline=deadline, optional=(OPTIONAL if explicit else THINKING_HINT) + hints)
        response = resp.json()
    except requests.Timeout:
        logger.warning("Model request %s timed out after %.1fs", call_id, time.monotonic() - started)
        raise LLMTimeoutError(f"Model generation exceeded the {settings.vllm_request_timeout}-second total deadline. The provider did not complete its response. Retry, turn off answer thinking, or increase the model timeout.")
    except requests.ConnectionError as e:
        raise LLMConnectionError(f"LLM connection failed: {e}")
    except requests.HTTPError as e:
        raise _http_error(e, payload, "LLM HTTP error") from e
    except json.JSONDecodeError as e:
        raise LLMError("LLM endpoint returned invalid JSON.") from e

    usage = response.get("usage") or {}
    logger.info("Model request %s completed in %.1fs; provider=%s; completion_tokens=%s; reasoning_tokens=%s",
                call_id, time.monotonic() - started, response.get("provider", "unknown"), usage.get("completion_tokens"),
                (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))

    if 'error' in response:
        raise RuntimeError(f"LLM error: {response['error']}")

    if 'choices' not in response or not response['choices']:
        raise LLMError("LLM endpoint returned no choices.")

    from src.generation.reasoning import final_text
    choice = response['choices'][0]
    if choice.get('finish_reason') == 'length':
        raise LLMOutputLimitError(
            f'LLM output token budget exhausted before completion: the model used all {max_tokens} output tokens, '
            'most likely by thinking too long. Set Thinking level to Low in Settings > Models, choose another '
            'model, or increase the answer output limit.')
    content = final_text(choice.get('message', {}).get('content'))
    if not content:
        raise LLMError('LLM returned no final answer; reasoning text is not an answer.')
    return content


def generate_stream(system_prompt, user_prompt, temperature=0.1, max_tokens=2048,
                    session_id: str | None = None, agent_id: str | None = None, *, reasoning_mode: str | None = None):
    """Stream tokens from the LLM. Yields content strings as they arrive.

    ``session_id`` / ``agent_id`` attach Switchyard headers for this POST
    without a ContextVar bind, so SSE threadpool iteration cannot trip
    'Token was created in a different Context' on generator cleanup.
    """
    payload = _build_payload(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        settings.vllm_model_name, temperature, max_tokens, stream=True, reasoning_mode=reasoning_mode,
    )

    if session_id:
        headers = {
            "x-switchyard-session-id": session_id,
            "x-switchyard-request-id": str(uuid.uuid4()),
        }
        if agent_id:
            headers["x-switchyard-agent-id"] = agent_id
        if settings.vllm_api_key:
            headers["Authorization"] = f"Bearer {settings.vllm_api_key}"
    else:
        headers = _request_headers()

    resp = _send_accepted(payload, lambda accepted: requests.post(
        f'{settings.vllm_base_url}/chat/completions',
        json=accepted,
        headers=headers,
        stream=True,
        timeout=settings.vllm_request_timeout,
        verify=settings.ssl_verify,
    ), deadline=time.monotonic() + settings.vllm_request_timeout)

    from src.generation.reasoning import FinalTextFilter
    parser = FinalTextFilter()
    emitted = False
    finish_reason = None
    try:
        for line in resp.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if chunk.get('error'):
                raise LLMError('Provider returned a streaming error.')
            choices = chunk.get('choices') or [{}]
            choice = choices[0] if isinstance(choices[0], dict) else {}
            finish_reason = choice.get('finish_reason') or finish_reason
            content = choice.get('delta', {}).get('content')
            if isinstance(content, str):
                visible = parser.feed(content)
                if visible:
                    emitted = emitted or bool(visible.strip())
                    yield visible
        tail = parser.feed('', final=True)
        if tail:
            emitted = emitted or bool(tail.strip())
            yield tail
        if finish_reason == 'length':
            raise LLMOutputLimitError('LLM output token budget exhausted before completion.')
        if not emitted:
            raise LLMError('LLM returned no final answer; reasoning text is not an answer.')
    finally:
        close = getattr(resp, 'close', None)
        if close:
            close()


def generate(system_prompt, user_prompt, temperature=0.1, max_tokens=2048, *, thinking=False, reasoning_mode=None,
             extend=True, full_first=False, brief=False, on_text=None):
    """Generate text using the LLM. ``thinking`` enables model reasoning for this call.
    ``on_text`` follows the text while it is written; see ``_call_llm``.

    A model that thinks before it replies can pass a short step's ``max_tokens``. It is
    then asked once more with the full output limit, unless ``extend`` is off. If it fills
    that too, it is asked a last time to think less: some models now and then think
    without end, and answer the same question at a low level.

    ``full_first`` is for steps with long results: it starts with the full output limit,
    and uses ``max_tokens`` only if the model has no room for that much.

    ``brief`` is for simple steps that are done many times: the model is asked to think
    little, if it can and if nobody chose a thinking level."""
    full = settings.llm_max_output_tokens
    brief = brief and settings.llm_reasoning_effort == "default"

    def call(limit, **changes):
        with model_health.listening():
            return _call_llm(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model=settings.vllm_model_name,
                temperature=temperature,
                max_tokens=limit,
                thinking=thinking,
                **({"reasoning_mode": reasoning_mode} if reasoning_mode is not None else {}),
                **({"on_text": on_text} if on_text is not None else {}),
                **({"effort": "low", "hints": ("reasoning_effort",)} if brief else {}),
                **changes,
            )

    def call_in_full():
        try:
            return call(max(full, max_tokens))
        except LLMOutputLimitError as limit:
            if brief or settings.llm_reasoning_effort == "low" or reasoning_mode == "disabled":
                raise
            logger.warning("The model used its full output limit; asking again at a low thinking level")
            try:
                return call(max(full, max_tokens), effort="low")
            except LLMConnectionError:
                raise
            except LLMError as e:
                if isinstance(e.__cause__, requests.HTTPError):
                    raise limit from e  # it has no thinking levels, which nobody asked for
                raise

    if not extend:
        original_content = call(max_tokens)
    elif max_tokens >= full:
        original_content = call_in_full()
    elif full_first:
        try:
            original_content = call_in_full()
        except (LLMConnectionError, LLMOutputLimitError):
            raise
        except LLMError as e:
            if not isinstance(e.__cause__, requests.HTTPError):
                raise
            logger.warning("The model refused %s output tokens; asking again with %s", full, max_tokens)
            original_content = call(max_tokens)
    else:
        try:
            original_content = call(max_tokens)
        except LLMOutputLimitError:
            logger.warning("The model needed more than %s output tokens; asking again with %s", max_tokens, full)
            original_content = call_in_full()

    from src.generation.reasoning import final_text
    content = final_text(original_content)
    if not content:
        raise LLMError("LLM returned no final answer; reasoning text is not an answer.")
    return content


def generate_vision(
    system_prompt: str,
    user_prompt: str,
    image_bytes: bytes,
    *,
    mime_type: str = "image/png",
    temperature: float = 0.0,
    max_tokens: int = 2048,
    timeout: int | None = None,
) -> str:
    """Multimodal chat-completions call (image + text).

    Uses the OpenAI-compatible content-parts format so it works with OpenAI
    vision models and most vLLM multimodal servers. Failures raise LLMError
    subclasses; callers should fail-open for ingest paths.
    """
    import base64

    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime_type};base64,{b64}"
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]
    model = settings.vllm_model_name
    logger.info(
        f"Vision LLM call: model={model}, image_bytes={len(image_bytes)}, max_tokens={max_tokens}"
    )
    payload = _build_payload(messages, model, temperature, max_tokens, thinking=False)

    headers = _request_headers()

    req_timeout = timeout if timeout is not None else settings.vllm_request_timeout
    try:
        resp = _send_accepted(payload, lambda accepted: post_json(
            f"{settings.vllm_base_url}/chat/completions",
            json=accepted,
            headers=headers,
            timeout=req_timeout,
            verify=settings.ssl_verify,
        ), deadline=time.monotonic() + req_timeout)
        response = resp.json()
    except requests.Timeout:
        raise LLMTimeoutError(f"Vision LLM request timed out after {req_timeout}s")
    except requests.ConnectionError as e:
        raise LLMConnectionError(f"Vision LLM connection failed: {e}")
    except requests.HTTPError as e:
        raise _http_error(e, payload, "Vision LLM HTTP error") from e

    try:
        if response["choices"][0].get("finish_reason") == "length":
            raise LLMOutputLimitError("Vision LLM output token budget exhausted before completion.")
        original_content = response["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError("Vision LLM returned an unexpected response structure.") from e

    if isinstance(original_content, list):
        # Some servers return content as a list of parts
        parts = []
        for part in original_content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(part.get("text") or "")
            elif isinstance(part, str):
                parts.append(part)
        original_content = "".join(parts)

    from src.generation.reasoning import final_text
    content = final_text(original_content)
    if not content:
        raise LLMError("Vision LLM returned no final answer; reasoning text is not an answer.")
    return content


def parse_json_response(text: str) -> dict:
    """Parse JSON from LLM output, stripping markdown fences and thinking blocks."""
    if not text:
        raise ValueError("Empty response text")

    from src.generation.reasoning import final_text
    text = final_text(text)
    if not text:
        raise ValueError("No final content found after stripping reasoning")

    text = re.sub(r"```(?:json)?\s*", "", text).replace("```", "").strip()

    if not text:
        raise ValueError("No content remaining after stripping formatting")

    return json.loads(text)
