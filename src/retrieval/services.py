"""Whether the outside embedding and reranking services answer, by what the newest calls showed."""
from __future__ import annotations

import threading
import time

EMBEDDING, RERANKER = "embedding", "reranker"
REST = 60  # seconds in which a service that failed isn't asked again if there is a replacement for it

_lock = threading.Lock()
_known: dict[str, dict] = {}


def worked(name: str) -> None:
    with _lock:
        _known[name] = {"working": True, "since": None, "last_answer": time.time(), "error": "", "failed_at": None}


def failed(name: str, error: Exception) -> None:
    with _lock:
        before = _known.get(name, {})
        _known[name] = {"working": False, "since": before.get("since") or time.time(),
                        "last_answer": before.get("last_answer"), "error": str(error)[:300], "failed_at": time.monotonic()}


def state(name: str) -> dict:
    """``working`` is None until the first call. Times are seconds since 1970."""
    with _lock:
        return dict(_known.get(name) or {"working": None, "since": None, "last_answer": None, "error": "", "failed_at": None})


def resting(name: str) -> bool:
    failed_at = state(name)["failed_at"]
    return failed_at is not None and time.monotonic() - failed_at < REST


def forget() -> None:
    with _lock:
        _known.clear()


def headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key.strip()}"} if key.strip() else {}


class NotAvailable(RuntimeError):
    """Something Sauron needs doesn't work right now. The text is for the person who asked."""
