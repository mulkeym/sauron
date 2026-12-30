"""Questions and names are kept for a limited time, and rows from older versions stay readable."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from src.config import Settings
from src.db.metadata import MetadataStore
from src.db.models import QueryActivity, QueryMetrics

NOW = datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def store():
    s = MetadataStore("sqlite+aiosqlite:///:memory:")
    await s.init()
    async with s.session_factory() as session:
        for days in (0, 89, 91, 400):
            at = NOW - timedelta(days=days)
            session.add(QueryActivity(source="rest", tool="query", query_text=f"{days} days ago", created_at=at))
            session.add(QueryMetrics(query_text=f"{days} days ago", created_at=at))
        await session.commit()
    return s


async def kept(store, table):
    async with store.session_factory() as session:
        return sorted((await session.execute(select(table.query_text))).scalars())


@pytest.mark.asyncio
async def test_questions_older_than_the_limit_are_deleted_everywhere(store):
    assert await store.forget_questions(90, now=NOW) == 4
    for table in (QueryActivity, QueryMetrics):
        assert await kept(store, table) == ["0 days ago", "89 days ago"]


@pytest.mark.asyncio
async def test_zero_keeps_everything(store):
    assert await store.forget_questions(0, now=NOW) == 0
    assert len(await kept(store, QueryActivity)) == 4


def test_the_limit_is_90_days_unless_changed():
    assert Settings().question_history_days == 90
    with pytest.raises(ValueError):
        Settings(question_history_days=-1)


@pytest.mark.asyncio
async def test_the_server_deletes_at_once_and_goes_on_after_a_failure(monkeypatch):
    from src.audit import activity
    from src.config import settings
    monkeypatch.setattr(settings, "question_history_days", 30)
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            raise asyncio.CancelledError
    monkeypatch.setattr(activity.asyncio, "sleep", sleep)
    store = AsyncMock()
    store.forget_questions.side_effect = [RuntimeError("locked"), 0, 0]
    with pytest.raises(asyncio.CancelledError):
        await activity.forget_old_questions(store)
    assert [call.args for call in store.forget_questions.await_args_list] == [(30,)] * 3
    assert slept == [3600] * 3


@pytest.mark.asyncio
async def test_a_database_from_before_opens_and_keeps_its_questions(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE query_activity (id INTEGER PRIMARY KEY, created_at DATETIME, source VARCHAR NOT NULL, tool VARCHAR NOT NULL, "
                   "username VARCHAR, user_groups JSON, query_text VARCHAR, strategy VARCHAR, duration_seconds FLOAT, status VARCHAR, "
                   "cache_hit BOOLEAN, error VARCHAR)")
        db.execute("INSERT INTO query_activity VALUES (1, '2026-12-28 10:00:00.000000', 'openai', 'chat.completions', 'mike', '[]', "
                   "'which sites?', 'lookup', 81.5, 'ok', 0, '')")
    store = MetadataStore(f"sqlite+aiosqlite:///{path}")
    await store.init()
    (row,) = await store.list_recent_query_activity(5)
    assert (row.query_text, row.duration_seconds) == ("which sites?", 81.5)
    assert row.result is row.reason is row.steps is row.sources is row.notes is row.pictures is None
    await store.add_query_activity(source="rest", tool="query", result="answered", steps={"writing": 2.0}, sources=[], notes=[], pictures=0)
    assert (await store.list_recent_query_activity(1))[0].steps == {"writing": 2.0}
