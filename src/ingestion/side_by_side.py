"""Several model calls at a time while a file is read.

A model server that serves only a few calls at once lets the others wait, and their time
runs out. Without other calls beside it, the same call works. So it is put off and made
again alone, rather than taken for a failure that leaves a poorer result.
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar, copy_context

from src.config import settings
from src.generation.llm_client import LLMConnectionError, LLMTimeoutError

logger = logging.getLogger(__name__)

_beside_others: ContextVar[bool] = ContextVar("beside_other_calls", default=False)

# Reading the letters in a large picture needs much memory.
one_picture_in_memory = threading.Lock()


class _PutOff(BaseException):
    """Not an Exception, so that nothing settles for less before the call was made alone."""


@contextmanager
def model_call():
    """Around a call that ``side_by_side`` may have to make again alone."""
    try:
        yield
    except (LLMTimeoutError, LLMConnectionError) as error:
        if _beside_others.get():
            raise _PutOff from error
        raise


def side_by_side(work, items, report=lambda done: None) -> list:
    """``[work(item) for item in items]``, as many at a time as "LLM Concurrency" allows.

    After the first call that had to be put off, the rest is done one at a time.
    """
    items = list(items)
    results, waiting = {}, set(range(len(items)))
    workers = min(settings.llm_concurrency, len(items))
    if workers > 1:
        too_much = threading.Event()

        def attempt(n):
            if too_much.is_set():
                return
            _beside_others.set(True)
            try:
                results[n] = work(items[n])
            except _PutOff:
                too_much.set()
            except BaseException:
                too_much.set()  # the file cannot be read, so the rest is not needed
                raise
        with ThreadPoolExecutor(workers, thread_name_prefix="side-by-side") as pool:
            for job in as_completed([pool.submit(copy_context().run, attempt, n) for n in waiting]):
                job.result()
                report(len(results))
        waiting -= set(results)
        if waiting:
            logger.warning("The model server could not keep up with %d calls at once; %d are made one at a time",
                           workers, len(waiting))
    for n in sorted(waiting):
        results[n] = work(items[n])
        report(len(results))
    return [results[n] for n in range(len(items))]
