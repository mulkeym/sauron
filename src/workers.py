"""Tasks that take jobs from a queue, side by side. How many there are can change while they work."""
from __future__ import annotations

import asyncio


class Workers:
    def __init__(self, queue: asyncio.Queue, work):
        """``work(job)`` does one job and deals with its failures itself."""
        self.queue, self.work, self.wanted = queue, work, 0
        self._all: set[asyncio.Task] = set()
        self._waiting: set[asyncio.Task] = set()

    def fit(self, number: int) -> None:
        """Have this many. New ones begin at once. If there are too many, those without a job leave at once,
        and the others when they are done with theirs."""
        self.wanted = number
        for task in list(self._waiting)[:max(0, len(self._all) - number)]:
            self._waiting.discard(task)
            self._all.discard(task)
            task.cancel()  # a job that was just about to reach it stays in the queue
        while len(self._all) < number:
            self._all.add(asyncio.create_task(self._go()))

    async def _go(self) -> None:
        me = asyncio.current_task()
        try:
            while len(self._all) <= self.wanted:
                self._waiting.add(me)
                try:
                    job = await self.queue.get()
                finally:
                    self._waiting.discard(me)
                try:
                    await self.work(job)
                finally:
                    self.queue.task_done()
        finally:
            self._all.discard(me)

    async def stop(self) -> None:
        """Break off everything, also jobs that have begun."""
        tasks = list(self._all)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
