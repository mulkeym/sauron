from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from src.audit import statistics
from src.db.metadata import MetadataStore
from src.db.models import QueryActivity

NOW = datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def store():
    s = MetadataStore("sqlite+aiosqlite:///:memory:")
    await s.init()

    async def add(result="answered", hours=1, seconds=60.0, **about):
        row = {"source": "openai", "tool": "chat.completions", "username": "alice", "query_text": "Which VLANs are used?",
               "strategy": "lookup", "status": "error" if result == "failed" else "ok", "reason": "", **about}
        async with s.session_factory() as session:
            session.add(QueryActivity(created_at=NOW - timedelta(hours=hours), duration_seconds=seconds, result=result, **row))
            await session.commit()
    s.add = add
    return s


async def overview(store, days=7, place=""):
    return statistics.overview(*await statistics.load(store, days, place, compare=True, now=NOW), days, now=NOW)


@pytest.mark.asyncio
async def test_a_period_without_questions(store):
    seen = await overview(store)
    assert seen["asked"] == 0 and seen["share"] is None and seen["typical"] is None
    assert seen["steps"] == [] and seen["kinds"] == [] and seen["reasons"] == [] and seen["missing"] == [] and seen["points"] == []


@pytest.mark.asyncio
async def test_results_are_counted_and_shared_out(store):
    for result, count in (("answered", 5), ("gaps", 2), ("no_answer", 2), ("failed", 1), ("asked_back", 1), ("stopped", 3)):
        for _ in range(count):
            await store.add(result)
    seen = await overview(store)
    assert seen["asked"] == 10 and seen["share"] == 70  # Asking back and stopping say nothing about the answers.
    assert [(r["result"], r["count"], r["percent"]) for r in seen["results"]] == [
        ("answered", 5, 50), ("gaps", 2, 20), ("no_answer", 2, 20), ("failed", 1, 10)]
    assert [(r["result"], r["count"]) for r in seen["others"]] == [("asked_back", 1), ("stopped", 3)]


@pytest.mark.asyncio
async def test_a_small_share_is_not_shown_as_none_or_all(store):
    for _ in range(299):
        await store.add()
    await store.add("failed")
    seen = await overview(store)
    assert seen["share"] == 99
    assert [r["percent"] for r in seen["results"]] == [99, 0, 0, 1]


@pytest.mark.asyncio
async def test_questions_from_before_count_for_time_only(store):
    await store.add(None, seconds=100)
    await store.add(None, seconds=5, status="error", error="x")
    seen = await overview(store)
    assert seen["asked"] == 0 and seen["share"] is None and seen["older"] == 2
    assert seen["typical"] == 100
    assert sorted(p["result"] for p in seen["points"]) == ["failed", "older"]


@pytest.mark.asyncio
async def test_times_are_those_of_answers(store):
    for seconds in range(10, 110, 10):
        await store.add(seconds=seconds)
    await store.add("no_answer", seconds=1)
    await store.add("failed", seconds=900)
    seen = await overview(store)
    assert seen["typical"] == 55 and seen["slow"] == 90 and seen["written"] == 10


@pytest.mark.asyncio
async def test_the_period_before_is_compared_if_it_had_enough_questions(store):
    for _ in range(10):
        await store.add(seconds=50)
    assert (await overview(store))["before"] is None
    for n in range(10):
        await store.add("no_answer" if n < 5 else "answered", hours=24 * 8, seconds=80)
    assert (await overview(store))["before"] == {"points": 50, "seconds": -30}


@pytest.mark.asyncio
async def test_steps_are_averages_that_add_up(store):
    await store.add(steps={"searching": 10, "writing": 30, "checking": 5})
    await store.add(steps={"searching": 20, "reading": 40, "writing": 50, "checking": 5})
    await store.add("failed", steps={"searching": 900})
    await store.add(steps=None)
    seen = await overview(store)
    assert [(s["step"], s["seconds"]) for s in seen["steps"]] == [
        ("searching", 15), ("reading", 20), ("writing", 40), ("checking", 5)]
    assert sum(s["percent"] for s in seen["steps"]) == pytest.approx(100)


@pytest.mark.asyncio
async def test_kinds_of_questions_are_named_for_people(store):
    for strategy, seconds in (("lookup", 60), ("lookup", 80), ("structured", 40), ("analytical", 60), ("metadata", 1), ("strange", 5)):
        await store.add(strategy=strategy, seconds=seconds)
    assert [(k["name"], k["count"], k["typical"]) for k in (await overview(store))["kinds"]] == [
        ("From tables", 2, 50), ("Looking something up", 2, 70), ("About the files", 1, 1), ("Other", 1, 5)]


@pytest.mark.asyncio
async def test_reasons_are_ranked_and_explained(store):
    for reason in ("quotes_left_out", "quotes_left_out", "rows_left_out"):
        await store.add("gaps", reason=reason)
    await store.add("failed", reason="model_unreachable")
    await store.add("failed", reason="something_new")
    reasons = (await overview(store))["reasons"]
    assert [(r["reason"], r["result"], r["count"], r["share"]) for r in reasons][:2] == [
        ("quotes_left_out", "gaps", 2, 100), ("rows_left_out", "gaps", 1, 50)]
    assert all(r["title"] and r["advice"] for r in reasons)


def test_every_reason_that_is_recorded_is_explained():
    from src.audit import answers
    recorded = {code for code, _ in answers._GAPS} | set(answers._REFUSED.values()) | {
        "nothing_found", "excerpts_only", "unreadable", "too_long", "too_slow", "model_unreachable", "model_error", "search_unavailable", "internal"}
    assert recorded == set(statistics.REASONS)


@pytest.mark.asyncio
async def test_missing_topics_are_grouped_whatever_their_spelling(store):
    for text in ("which licence  do we need", "WHICH LICENCE DO WE NEED?", "Which licence do we need?"):
        await store.add("no_answer", reason="nothing_found", query_text=text)
    await store.add("no_answer", reason="nothing_found", query_text="Who is on call?")
    await store.add("no_answer", reason="quotes_unverified", query_text="It is in there")
    assert [(m["question"], m["count"]) for m in (await overview(store))["missing"]] == [
        ("Which licence do we need?", 3), ("Who is on call?", 1)]


@pytest.mark.asyncio
async def test_places_and_periods_choose_the_questions(store):
    await store.add(source="playground", tool="playground")
    await store.add(hours=30)
    await store.add(source="mcp", tool="ask")
    assert (await overview(store))["asked"] == 3
    assert (await overview(store, days=1))["asked"] == 2
    assert (await overview(store, place="playground"))["asked"] == 1
    assert (await overview(store, place="mcp"))["asked"] == 1


@pytest.mark.asyncio
async def test_tool_calls_are_no_questions(store):
    await store.add("", source="mcp", tool="list_sources", query_text="")
    await store.add("failed", source="mcp", tool="lookup_document", query_text="missing.pdf")
    await store.add()
    seen = await overview(store)
    assert seen["asked"] == 1 and seen["share"] == 100 and len(seen["points"]) == 1 and seen["reasons"] == []
    rows, _ = await statistics.load(store, 7, "", now=NOW)
    assert sorted(r.result for r in rows) == ["answered", "tool", "tool"]
    assert sorted(r.question for r in rows) == ["Which VLANs are used?", "list_sources", "lookup_document: missing.pdf"]


@pytest.mark.asyncio
async def test_many_questions_become_a_line_with_the_results_of_each_part(store, monkeypatch):
    monkeypatch.setattr(statistics, "MOST_MARKS", 4)
    for hours, seconds in ((1, 10), (2, 20), (3, 30), (4, 400), (24 * 6.9, 50)):
        await store.add(hours=hours, seconds=seconds)
    await store.add("failed", hours=1)
    seen = await overview(store)
    assert seen["points"] == [] and seen["every"] == "6 hours"
    assert len(seen["line"]) == 28
    last, first = seen["line"][-1], seen["line"][0]
    assert (last["typical"], last["low"], last["high"]) == (25, 17.5, 122.5) and last["results"]["failed"] == 1
    assert first["typical"] == 50 and seen["line"][5]["typical"] is None
    assert last["until"] == NOW.isoformat()


@pytest.mark.asyncio
async def test_points_carry_what_the_chart_shows(store):
    await store.add("gaps", hours=2, seconds=61.4, reason="rows_left_out", query_text="<b>Which?</b>")
    (point,) = (await overview(store))["points"]
    assert point == {"id": 1, "at": (NOW - timedelta(hours=2)).isoformat(), "seconds": 61.4, "result": "gaps", "question": "<b>Which?</b>"}


@pytest.mark.asyncio
async def test_finding_questions(store):
    await store.add(query_text="Which VLANs are used?")
    await store.add("gaps", reason="rows_left_out", query_text="Straße nach Süden?")
    await store.add("failed", reason="too_slow", username="bram", query_text="100% of them")
    rows, _ = await statistics.load(store, 7, "", now=NOW)
    found = lambda **about: [r.question for r in statistics.find(rows, **about)]
    assert found(words="vlans") == ["Which VLANs are used?"] and found(words="STRASSE") == ["Straße nach Süden?"]
    assert found(words="100%") == ["100% of them"] == found(words="bram") == found(result="failed")
    assert found(reason="rows_left_out") == ["Straße nach Süden?"]
    assert statistics.counts(rows) == {"answered": 1, "gaps": 1, "failed": 1}


@pytest.mark.parametrize("seconds, text", [(0.2, "0.2 s"), (1.24, "1.2 s"), (9.96, "10 s"), (42.4, "42 s"), (60, "1 min"), (99.6, "1 min 40 s"), (3600, "60 min")])
def test_durations_read_well(seconds, text):
    assert statistics.duration(seconds) == text
