"""Chunk failure isolation for the pinned LightRAG 1.5.7 pipeline.

Use the upstream parser, cache and merge; only change chunk scheduling. Never
return an empty successful extraction for a failed model call.

Some text names more than the model may list in one reply. Such a piece is read in
halves. Both count as the same piece, so the stored text and its sources stay as they are.
"""
import asyncio
import logging
import re

from lightrag import LightRAG
from lightrag.base import DocStatus
from lightrag.exceptions import PipelineCancelledException, IndexFlushError

logger = logging.getLogger(__name__)
FAILURES_KEY = "sauron_failed_chunks"
SMALLEST = 250  # characters. Two contracts in 1,800 characters have needed more than 4,096 tokens, without any repetition


class PartialGraphError(RuntimeError):
    """At least one chunk failed; the document must not appear complete."""


class GraphOutputLimit(RuntimeError):
    """The model's list about a piece was longer than it may be."""


def _halves(text: str) -> tuple[str, str]:
    """Cut a text near its middle, where a paragraph, a line, a sentence or at least a word ends."""
    middle, quarter = len(text) // 2, len(text) // 4
    for mark in ("\n\n", "\n", ". ", " "):
        found = text.rfind(mark, quarter, middle), text.find(mark, middle, len(text) - quarter)
        if cuts := [at + len(mark) for at in found if at >= 0]:
            middle = min(cuts, key=lambda at: abs(at - middle))
            break
    return text[:middle], text[middle:]


def _fatal(error: BaseException) -> bool:
    """Whether the other pieces must stop too. Going on after a failed write could leave a graph that can't be recovered."""
    return (isinstance(error, (asyncio.CancelledError, PipelineCancelledException, IndexFlushError))
            or isinstance(error, OSError) and not isinstance(error, TimeoutError))


def plain_reason(error: str) -> str:
    """An error for people: without the names of LightRAG's pieces and of Python's classes, and with the words of the model server."""
    if refused := re.search(r"Error code: (\d+) - .*?'message': (['\"])(.*?)\2[,}]", error):
        return f"The model server refused it ({refused[1]}): {refused[3]}"
    return re.sub(r"^\w+: (?:C\[\d+/\d+\]: \S+: )?", "", error)


class ResilientLightRAG(LightRAG):
    async def _read_piece(self, chunk_id, value, *args, **kwargs) -> list:
        """What one piece names. If that is too much for one reply, its halves are read."""
        try:
            return await super()._process_extract_entities({chunk_id: value}, *args, **kwargs)
        except GraphOutputLimit:
            if len(value["content"]) < 2 * SMALLEST:
                raise
        logger.info("Piece %s names more than fits in one reply, reading its halves", chunk_id)
        read = await asyncio.gather(*(self._read_piece(chunk_id, {**value, "content": half}, *args, **kwargs)
                                      for half in _halves(value["content"]) if half.strip()), return_exceptions=True)
        if errors := [e for e in read if isinstance(e, BaseException)]:
            raise next((e for e in errors if _fatal(e)), errors[0])
        return [result for half in read for result in half]

    async def _process_extract_entities(self, chunk, pipeline_status=None,
                                        pipeline_status_lock=None, truncation_tally=None):
        # A bounded worker pool avoids creating one task per document chunk.
        if not hasattr(self, "_sauron_failures"):
            self._sauron_failures = {}
        pending = iter(chunk.items())
        results = {}
        failures = {}

        async def worker():
            for chunk_id, value in pending:
                try:
                    results[chunk_id] = await self._read_piece(
                        chunk_id, value, pipeline_status, pipeline_status_lock, truncation_tally=truncation_tally)
                except (asyncio.CancelledError, Exception) as exc:
                    if _fatal(exc):
                        raise
                    failures[chunk_id] = f"{type(exc).__name__}: {exc}"[:500]
                    logger.warning("KG chunk %s failed; continuing other chunks: %s",
                                   chunk_id, failures[chunk_id])
                message = (f"Knowledge graph chunks attempted {len(results) + len(failures)}/{len(chunk)} "
                           f"({len(failures)} failed)")
                logger.info(message)
                if pipeline_status is not None and pipeline_status_lock is not None:
                    async with pipeline_status_lock:
                        pipeline_status["latest_message"] = message

        workers = [asyncio.create_task(worker()) for _ in range(
            min(len(chunk), max(1, self.llm_model_max_async)))]
        try:
            await asyncio.gather(*workers)
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            # Persist failure details after ainsert finishes, including when a
            # later merge fails. Each failure remains associated with its source.
            for chunk_id, error in failures.items():
                doc_id = chunk[chunk_id]["full_doc_id"]
                self._sauron_failures.setdefault(doc_id, {})[chunk_id] = error
        if failures and not results:
            raise PartialGraphError(
                f"All {len(chunk)} knowledge graph chunks failed; "
                f"first error: {plain_reason(next(iter(failures.values())))}")
        return [result for chunk_id in chunk for result in results.get(chunk_id, [])]

    async def ainsert(self, *args, **kwargs):
        self._sauron_failures = {}
        messages = []
        try:
            result = await super().ainsert(*args, **kwargs)
        finally:
            for doc_id, failures in self._sauron_failures.items():
                row = await self.doc_status.get_by_id(doc_id)
                if row is None:
                    messages.append(f"Knowledge graph incomplete: missing status for {doc_id}")
                    continue
                total = row.get("chunks_count", len(row.get("chunks_list") or []))
                reason = plain_reason(next(iter(failures.values())))
                missing = (f"{len(failures)} of {total} parts of this file are" if row.get("status") == DocStatus.PROCESSED else "this file is")
                message = (f"Knowledge graph incomplete: {missing} missing in it. Search still finds the text of the file. "
                           f"An administrator can complete the graph on the page Knowledge graph. Reason: {reason}")
                if row.get("status") != DocStatus.PROCESSED and (other := row.get("error_msg")) and reason not in other:
                    message += f". Then: {other}"
                messages.append(message)
                row.update(status=DocStatus.FAILED, error_msg=message)
                row["metadata"] = {**(row.get("metadata") or {}), FAILURES_KEY: failures}
                await self.doc_status.upsert({doc_id: row})
            if self._sauron_failures:
                await self.doc_status.index_done_callback()
        if self._sauron_failures:
            raise PartialGraphError("; ".join(messages))
        return result
