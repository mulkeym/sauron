"""How many questions a widget takes, and who has to wait."""
import asyncio
from types import SimpleNamespace

import pytest

from src.db.metadata import MetadataStore
from src.widgets import limits
from src.widgets.limits import Full, Reached

pytestmark = pytest.mark.asyncio
WIDGET = SimpleNamespace(id=1, per_person=3, per_day=5)


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(at=1_000_000.0)
    monkeypatch.setattr(limits.time, "time", lambda: now.at)
    return now


async def test_questions_per_person_and_hour(store, clock):  # noqa: F811
    for _ in range(3):
        await limits.count(store, WIDGET, "ana")
        clock.at += 600
    with pytest.raises(Reached) as reached:
        await limits.count(store, WIDGET, "ana")
    assert reached.value.again_at == 1_000_000 + 3600, "When the oldest one is an hour old"
    assert str(reached.value) == "You have asked 3 questions in the last hour."
    await limits.count(store, WIDGET, "ben")
    clock.at = 1_000_000 + 3600
    await limits.count(store, WIDGET, "ana")
    with pytest.raises(Reached):
        await limits.count(store, WIDGET, "ana")


async def test_questions_per_day_are_for_all_together(store, clock):  # noqa: F811
    for n in range(5):
        await limits.count(store, WIDGET, f"person {n}")
        clock.at += 3600
    with pytest.raises(Reached) as reached:
        await limits.count(store, WIDGET, "another")
    assert reached.value.again_at == 1_000_000 + 86400 and "people" in str(reached.value).lower() and "5" not in str(reached.value)
    await limits.count(store, SimpleNamespace(id=2, per_person=3, per_day=5), "another")


async def test_one_question_is_singular(store, clock):  # noqa: F811
    one = SimpleNamespace(id=1, per_person=1, per_day=5)
    await limits.count(store, one, "ana")
    with pytest.raises(Reached, match="You have asked 1 question in the last hour."):
        await limits.count(store, one, "ana")


async def test_a_restart_forgets_nothing_and_names_arent_kept(store, clock, tmp_path):  # noqa: F811
    from sqlalchemy import text
    for _ in range(3):
        await limits.count(store, WIDGET, "ana@example.org")
    again = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    with pytest.raises(Reached):
        await limits.count(again, WIDGET, "ana@example.org")
    async with again.engine.begin() as db:
        kept = str((await db.execute(text("SELECT * FROM widget_questions"))).all())
    await again.engine.dispose()
    assert "ana" not in kept


async def test_old_counts_are_deleted(store, clock):  # noqa: F811
    from sqlalchemy import text
    await limits.count(store, WIDGET, "ana")
    clock.at += 86401
    await limits.forget(store)
    async with store.engine.begin() as db:
        assert (await db.execute(text("SELECT count(*) FROM widget_questions"))).scalar() == 0


async def test_two_at_the_same_moment_dont_slip_through(store, clock):  # noqa: F811
    one = SimpleNamespace(id=1, per_person=1, per_day=5)
    came = await asyncio.gather(*(limits.count(store, one, "ana") for _ in range(6)), return_exceptions=True)
    assert sum(c is None for c in came) == 1 and all(c is None or isinstance(c, Reached) for c in came)


# The line

class Visitor:
    """Somebody whose question waits for its turn, and then takes as long as it likes."""
    def __init__(self, widget=1, at_once=2, longest=20):
        self.told, self.inside, self.done = [], asyncio.Event(), asyncio.Event()
        self.task = asyncio.create_task(self.ask(widget, at_once, longest))

    async def ask(self, widget, at_once, longest):
        async with limits.turn(widget, at_once, longest, self.told.append):
            self.inside.set()
            await self.done.wait()

    async def leave(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def empty():
    limits._lines.clear()
    yield
    assert not limits._lines, "Nobody is left behind"


async def test_others_wait_in_line_and_see_their_place():
    a, b, c, d = (Visitor() for _ in range(4))
    await settle()
    assert a.inside.is_set() and b.inside.is_set() and not c.inside.is_set()
    assert (a.told, c.told, d.told) == ([], [1], [2]) and limits.waiting(1) == 2
    a.done.set()
    await settle()
    assert c.inside.is_set() and d.told == [2, 1] and not d.inside.is_set()
    for one in (b, c, d):
        one.done.set()
    await settle()
    assert d.inside.is_set()


async def test_who_leaves_the_line_makes_room():
    a, b, c, d = (Visitor(at_once=1) for _ in range(4))
    await settle()
    await b.leave()
    await settle()
    assert (c.told, d.told) == ([2, 1], [3, 2])
    await a.leave()
    await settle()
    assert c.inside.is_set() and d.told == [3, 2, 1]
    c.done.set(), d.done.set()
    await settle()


async def test_who_leaves_just_as_their_turn_comes_passes_it_on():
    a, b, c = (Visitor(at_once=1) for _ in range(3))
    await settle()
    a.done.set()
    a_task = a.task
    await a_task
    b.task.cancel()  # its turn was given, and it hasn't noticed yet
    await settle()
    assert c.inside.is_set()
    c.done.set()
    await settle()


async def test_an_error_frees_the_place():
    with pytest.raises(RuntimeError):
        async with limits.turn(1, 1, 5, print):
            raise RuntimeError
    async with limits.turn(1, 1, 0, print):
        pass


async def test_a_changed_number_counts_from_the_next_question_on():
    a, b, c = (Visitor(at_once=1) for _ in range(3))
    await settle()
    d, e = Visitor(at_once=3), Visitor(at_once=3)
    await settle()
    assert b.inside.is_set() and c.inside.is_set() and not d.inside.is_set()
    for one in (a, b, c, d, e):
        one.done.set()
    await settle()


async def test_a_full_line():
    a, b = Visitor(at_once=1, longest=1), Visitor(at_once=1, longest=1)
    await settle()
    with pytest.raises(Full, match="busy"):
        async with limits.turn(1, 1, 1, print):
            pass
    other = Visitor(widget=2, at_once=1, longest=0)
    await settle()
    assert other.inside.is_set(), "Widgets don't wait for each other"
    for one in (a, b, other):
        one.done.set()
    await settle()
