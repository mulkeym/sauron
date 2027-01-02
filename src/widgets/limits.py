"""How many questions a widget takes, and the line of those who wait for their turn."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Callable

from sqlalchemy import delete, func, insert, literal, select

from src.db.models import WidgetQuestion
from src.sso.sessions import keyed

HOUR, DAY = 3600, 86400
BUSY = "This chat is very busy right now. Ask again in a few minutes."


class Reached(Exception):
    def __init__(self, text: str, again_at: int):
        super().__init__(text)
        self.again_at = again_at


class Full(Exception):
    """Too many wait already."""


# Questions per hour and day

def _asked(widget_id: int, since: int, person: str | None = None):
    chosen = [WidgetQuestion.widget_id == widget_id, WidgetQuestion.at > since]
    return chosen if person is None else [*chosen, WidgetQuestion.person == person]


async def count(store, widget, person: str) -> None:
    """Count one question, or say that it is one too many. ``person`` is whatever tells people apart."""
    now, who = int(time.time()), keyed("widget-person", f"{widget.id}:{person}")
    hour, day = _asked(widget.id, now - HOUR, who), _asked(widget.id, now - DAY)
    def number(asked):
        return select(func.count()).select_from(WidgetQuestion).where(*asked).scalar_subquery()
    async with store.session_factory() as db:
        # One statement, so that two questions at the same moment can't both be the last one.
        done = await db.execute(insert(WidgetQuestion).from_select(["widget_id", "person", "at"], select(literal(widget.id), literal(who), literal(now)).where(
            number(hour) < widget.per_person, number(day) < widget.per_day)))
        await db.commit()
        if done.rowcount == 1:
            return
        for asked, allowed, seconds, text in (
                (day, widget.per_day, DAY, "People have asked as many questions here as one day allows."),
                (hour, widget.per_person, HOUR, f"You have asked {widget.per_person} question{'s' if widget.per_person > 1 else ''} in the last hour.")):
            # It is the one that has to become old enough before another one is allowed.
            oldest = (await db.execute(select(WidgetQuestion.at).where(*asked).order_by(WidgetQuestion.at.desc()).offset(allowed - 1).limit(1))).scalar()
            if oldest is not None:
                raise Reached(text, oldest + seconds)


async def forget(store) -> None:
    async with store.session_factory() as db:
        await db.execute(delete(WidgetQuestion).where(WidgetQuestion.at <= int(time.time()) - DAY))
        await db.commit()


# The line. It is in memory, like the questions that are being answered.

@dataclass
class _Place:
    told: Callable[[int], None]
    turn: asyncio.Future
    number: int = 0
    given: bool = False


@dataclass
class _Line:
    at_once: int = 1
    busy: int = 0
    waiting: list[_Place] = field(default_factory=list)

    def move(self) -> None:
        while self.waiting and self.busy < self.at_once:
            first = self.waiting.pop(0)
            if not first.turn.done():  # otherwise they left a moment ago
                first.given = True
                self.busy += 1
                first.turn.set_result(None)
        for number, place in enumerate(self.waiting, 1):
            if place.number != number:
                place.number = number
                place.told(number)


_lines: dict[int, _Line] = {}


def waiting(widget_id: int) -> int:
    return len(_lines[widget_id].waiting) if widget_id in _lines else 0


@asynccontextmanager
async def turn(widget_id: int, at_once: int, longest: int, told: Callable[[int], None]):
    """Wait until fewer than ``at_once`` questions of the widget are being answered. ``told`` gets the place in line, and every new one."""
    line = _lines.setdefault(widget_id, _Line())
    line.at_once = at_once
    line.move()
    try:
        if line.waiting or line.busy >= at_once:
            if len(line.waiting) >= longest:
                raise Full(BUSY)
            await _wait(line, _Place(told, asyncio.get_running_loop().create_future()))
        else:
            line.busy += 1
        try:
            yield
        finally:
            line.busy -= 1
            line.move()
    finally:
        if not line.busy and not line.waiting:
            _lines.pop(widget_id, None)


async def _wait(line: _Line, place: _Place) -> None:
    line.waiting.append(place)
    line.move()
    try:
        await place.turn
    except BaseException:
        if place.given:
            line.busy -= 1
        elif place in line.waiting:
            line.waiting.remove(place)
        line.move()
        raise
