"""What became of a question, noted while it is answered.

The code that makes an answer says what happened. Nothing is guessed from the answer's text.
"""
from __future__ import annotations

import asyncio
import re
import threading
import time
from contextvars import ContextVar

ANSWERED, GAPS, NO_ANSWER, FAILED, ASKED_BACK, STOPPED = "answered", "gaps", "no_answer", "failed", "asked_back", "stopped"
STEPS = ("searching", "reading", "writing", "checking")

# Why there is no answer, by the reason the check of the answer gave.
_REFUSED = {"unsupported_quote": "quotes_unverified", "sources_unverified": "sources_unverified", "no_figures": "no_figures"}

# Limitations that mean something of the answer is missing. The others are kept as notes: they
# come with about half of all complete answers, so counting them would tell nobody anything.
_GAPS = [(code, re.compile(pattern)) for code, pattern in (
    ("quotes_left_out", r"\d+ quotations? or commands? (?:was|were) left out"),
    ("rows_left_out", r"Only the first \d+ of the \d+ table rows|The table query stopped at \d+ rows"
                      r"|Only the \d+ rows? that match(?:es)? the question best"),
    ("search_stopped", r"The search stopped at its time limit"),
    ("documents_unread", r"Not everything was read|\d+ of the \d+ passages found didn't fit"
                         r"|The summaries of the files were too long to use in full"),
    ("parts_left_out", r"The question has \d+ parts, and only the first"),
    ("search_failed", r"The knowledge graph could not be searched|The lookup in spreadsheet tables failed"
                      r"|The tables stored from the documents could not be read|Diagram search was unavailable"),
    ("kind_unknown", r"The type of question could not be determined"),
    ("picture_missing", r"The cited diagram image is unavailable"),
)]

# Passages Sauron put together itself. They name no document.
_COMBINED = {"map-reduce", "knowledge-graph", "metadata-context", "database-results"}

_current: ContextVar[Record | None] = ContextVar("answer_record", default=None)


def gap(warning: str) -> str:
    """Which part of the answer is missing according to a limitation, or nothing."""
    return next((code for code, pattern in _GAPS if pattern.match(warning)), "")


class Record:
    """One question. Steps run in worker threads too, so every change takes the lock."""

    def __init__(self):
        self.result = self.reason = ""
        self.steps: dict[str, float] = {}
        self.sources: list[dict] = []
        self.notes: list[str] = []
        self.pictures = 0
        self.started = self._since = time.monotonic()
        self._step = STEPS[0]
        self._lock = threading.Lock()

    def step(self, name: str) -> None:
        with self._lock:
            now = time.monotonic()
            self.steps[self._step] = self.steps.get(self._step, 0.0) + now - self._since
            self._step, self._since = name, now

    def made(self, result: dict) -> None:
        kind, why = result.get("response_kind", "answer"), result.get("validation_reason", "")
        if kind == "clarification":
            self.result, self.reason = ASKED_BACK, ""
        elif why == "invalid_answer_format":
            self.result, self.reason = FAILED, "unreadable"
        elif kind == "insufficient_evidence":
            self.result, self.reason = NO_ANSWER, _REFUSED.get(why, "nothing_found")
        elif why == "source_excerpt_fallback":
            self.result, self.reason = GAPS, "excerpts_only"
        else:
            self.result, self.reason = ANSWERED, ""

    def sent(self, citations, warnings, images) -> None:
        sources: dict[str, list] = {}
        for c in citations:
            if c.doc_id in _COMBINED:
                continue
            pages = sources.setdefault(c.filename, [])
            if c.page is not None and [c.page, c.page_end or c.page] not in pages:
                pages.append([c.page, c.page_end or c.page])
        self.sources = [{"name": name, "pages": pages} for name, pages in sources.items()]
        self.notes, self.pictures = list(warnings), len(images or [])
        if self.result == ANSWERED:
            self.reason = next(filter(None, map(gap, warnings)), "")
            self.result = GAPS if self.reason else ANSWERED

    def failed(self, error: BaseException) -> None:
        if isinstance(error, asyncio.CancelledError):
            self.result, self.reason = STOPPED, ""
        else:
            self.result, self.reason = FAILED, _failure(error)

    def close(self) -> float:
        """End the last step. Returns the seconds since the question came in."""
        self.step(STEPS[-1])
        self.steps = {name: round(self.steps[name], 1) for name in STEPS if self.steps.get(name, 0) >= 0.05}
        return self._since - self.started


def _failure(error: BaseException) -> str:
    from src.generation.llm_client import LLMConnectionError, LLMError, LLMOutputLimitError, LLMTimeoutError
    from src.retrieval.services import NotAvailable
    for kinds, reason in (((NotAvailable,), "search_unavailable"), ((LLMOutputLimitError,), "too_long"), ((LLMTimeoutError, TimeoutError), "too_slow"),
                          ((LLMConnectionError,), "model_unreachable"), ((LLMError,), "model_error")):
        if isinstance(error, kinds):
            return reason
    return "internal"


def step(name: str) -> None:
    """The question being answered enters this step."""
    if record := _current.get():
        record.step(name)


def made(result: dict) -> None:
    """This is the answer, as the code that made and checked it returned it."""
    if record := _current.get():
        record.made(result)


def sent(citations, warnings, images) -> None:
    """This goes out with the answer."""
    if record := _current.get():
        record.sent(citations, warnings, images)
