"""Whether the model server answers: what the newest calls showed, and a check while someone looks."""
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager

import requests

from src.config import settings

CHECK_AGAIN = 30  # seconds
PATIENCE = 0.8  # how long a page waits for a check

_server: tuple = ()
_failing_since: float | None = None
_last_answer: float | None = None
_checked: float | None = None
_check: asyncio.Task | None = None


def forget() -> None:
    """Start afresh, because another server is configured."""
    global _server, _failing_since, _last_answer, _checked, _check
    _server = (settings.vllm_base_url, settings.vllm_model_name)
    _failing_since = _last_answer = _checked = _check = None


def _same_server() -> None:
    if _server != (settings.vllm_base_url, settings.vllm_model_name):
        forget()


def _worked() -> None:
    global _failing_since, _last_answer
    _failing_since, _last_answer = None, time.time()


def _failed() -> None:
    global _failing_since
    _failing_since = _failing_since or time.time()


def _is_the_servers_fault(error: Exception) -> bool:
    from src.generation.llm_client import LLMConnectionError, LLMTimeoutError
    if isinstance(error, (LLMConnectionError, LLMTimeoutError)):
        return True
    response = getattr(error.__cause__, "response", None)
    return response is not None and (response.status_code >= 500 or response.status_code in (401, 403, 404))


@contextmanager
def listening():
    """Learn from a call to the model how its server is doing."""
    from src.generation.llm_client import LLMError
    _same_server()
    try:
        yield
    except LLMError as error:
        if _is_the_servers_fault(error):
            _failed()
        raise
    _worked()


def _ask() -> None:
    from src.generation import llm_client
    if not _failing_since:
        key = settings.vllm_api_key
        reply = requests.get(f"{settings.vllm_base_url}/models", timeout=5, verify=settings.ssl_verify,
                             headers={"Authorization": f"Bearer {key}"} if key else {})
        if reply.status_code not in (404, 405, 501):  # Not every server can list its models.
            return reply.raise_for_status()
    # A proxy can list models while the one behind it is off, so ask the model itself.
    llm_client.check_model(settings.vllm_base_url, settings.vllm_api_key, settings.vllm_model_name)
    _worked()


async def _look() -> None:
    global _checked
    try:
        await asyncio.to_thread(_ask)
    except Exception:
        _failed()
    _checked = time.monotonic()


async def state() -> dict:
    """``working`` is None until the first check has ended. Times are seconds since 1970."""
    global _check
    _same_server()
    if (_check is None or _check.done()) and (_checked is None or time.monotonic() - _checked >= CHECK_AGAIN):
        _check = asyncio.create_task(_look())
        await asyncio.wait({_check}, timeout=PATIENCE)
    return {"working": False if _failing_since else True if _checked is not None or _last_answer else None,
            "since": _failing_since, "last_answer": _last_answer}
