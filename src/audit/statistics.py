"""Numbers about how questions were answered, for the control panel."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import mean, median, quantiles

from sqlalchemy import func, select

from src.audit.activity import answers_a_question
from src.audit.answers import ANSWERED, ASKED_BACK, FAILED, GAPS, NO_ANSWER, STEPS, STOPPED
from src.branding import branded
from src.db.models import QueryActivity

COUNTED = (ANSWERED, GAPS, NO_ANSWER, FAILED)
OLDER, TOOL = "older", "tool"  # From before results were recorded; a tool call that answers no question.
PERIODS = {1: "Last 24 hours", 7: "7 days", 30: "30 days", 90: "90 days"}
PLACES = {"openai": "Open WebUI", "playground": "Playground", "widget": "Chat widgets", "mcp": "Agents", "rest": "Other programs"}
MOST_MARKS = 400  # More than that can't be told apart in the chart.
PARTS = {1: (timedelta(hours=1), "hour"), 7: (timedelta(hours=6), "6 hours"), 30: (timedelta(days=1), "day"), 90: (timedelta(days=7), "week")}
ENOUGH = 5  # Fewer questions than that are no basis for a comparison.

KINDS = {
    "lookup": "Looking something up", "procedure": "How to do something", "troubleshooting": "Finding a fault",
    "sweep": "Across all documents", "cross_reference": "Comparing documents", "analytical": "From tables", "structured": "From tables",
    "temporal": "About a period of time", "metadata": "About the files", "cache": "Asked before",
}

REASONS = {
    "quotes_left_out": ("A quotation wasn't found in its document and was left out", "The rest of the answer was kept."),
    "rows_left_out": ("Not all rows of a table are in the answer", "A question about fewer rows gets them all."),
    "search_stopped": ("The search reached its time limit", "The limit is under Settings, Models. 0 sets none."),
    "documents_unread": ("Not everything that was found is in the answer", "A narrower question leaves more room."),
    "parts_left_out": ("The question had more parts than Sauron searches for", "An answer profile sets how many parts get a search."),
    "search_failed": ("A search in tables, diagrams or the knowledge graph failed", "The log of the server says why."),
    "kind_unknown": ("Sauron couldn't tell what kind of question it was", "Only the best matching passages were used."),
    "picture_missing": ("A picture of the answer is missing", "Read its document again."),
    "excerpts_only": ("Only passages were shown, without an answer", "The written answer didn't match its sources."),
    "nothing_found": ("The documents contain nothing about it", "Uploading a document about it would help."),
    "quotes_unverified": ("The quotations couldn't be verified", "Passages were found, but the answer quoted them wrongly."),
    "sources_unverified": ("The answer didn't name its sources", "It was held back, because nobody could check it."),
    "no_figures": ("There is no picture like that", "Pictures are stored when a document is read."),
    "unreadable": ("The model replied in a form that can't be read", "If it happens often, choose another model."),
    "too_long": ("The answer was longer than the model may write", "Raise the output limit under Settings, Models."),
    "too_slow": ("It took longer than allowed", "The time limits are under Settings, Models."),
    "search_unavailable": ("The documents couldn't be searched", "Check the embedding model under Settings, Models."),
    "model_unreachable": ("The model server didn't answer", "Check the model server, then Settings, Models."),
    "model_error": ("The model server reported an error", "The question's details show the message."),
    "internal": ("An error in Sauron", "The question's details and the server's log say more."),
}


def about(reason: str | None) -> tuple[str, ...] | None:
    """What a reason means and what helps, for people."""
    return tuple(branded(text) for text in REASONS[reason]) if reason in REASONS else None


@dataclass(frozen=True)
class Question:
    id: int
    at: datetime
    place: str
    question: str
    who: str
    kind: str
    seconds: float
    result: str
    reason: str
    steps: dict
    recorded: bool  # False for questions from before results were recorded


def question(row) -> Question:
    """One recorded row the way the control panel shows it."""
    result, text = row.result, row.query_text
    if not answers_a_question(row.source, row.tool):
        result, text = TOOL, f"{row.tool}: {row.query_text}" if row.query_text else row.tool
    elif not result:
        result = FAILED if row.status == "error" else OLDER
    return Question(row.id, row.created_at.replace(tzinfo=timezone.utc), row.source, text, row.username or "",
                    KINDS.get(row.strategy, "Other"), row.duration_seconds or 0.0, result, row.reason or "", row.steps or {}, row.result is not None)


async def load(store, days: int, place: str = "", *, compare: bool = False, now: datetime | None = None) -> tuple[list[Question], list[Question]]:
    """The questions of the last days, newest first, and to compare them those of as many days before."""
    now = now or datetime.now(timezone.utc)
    q = QueryActivity
    wanted = select(q.id, q.created_at, q.source, q.tool, q.query_text, q.username, q.strategy, q.duration_seconds, q.status,
                    q.result, q.reason, q.steps).where(q.created_at > now - timedelta(days=2 * days if compare else days), q.created_at <= now)
    if place:
        wanted = wanted.where(q.source == place)
    async with store.session_factory() as session:
        rows = [question(row) for row in await session.execute(wanted.order_by(q.created_at.desc(), q.id.desc()))]
    since = now - timedelta(days=days)
    return [r for r in rows if r.at > since], [r for r in rows if r.at <= since]


async def per_widget(store, days: int = 7) -> Counter:
    """How many questions each chat widget had, by the name in its address."""
    q = QueryActivity
    wanted = select(q.tool, func.count()).where(q.source == "widget", q.created_at > datetime.now(timezone.utc) - timedelta(days=days)).group_by(q.tool)
    async with store.session_factory() as session:
        return Counter(dict((await session.execute(wanted)).tuples().all()))


def percent(part: float, whole: float) -> int:
    """Rounded, but some is never shown as nothing, nor most as all."""
    if not part or part == whole:
        return 100 if part else 0
    return min(99, max(1, round(100 * part / whole)))


def duration(seconds: float) -> str:
    if round(seconds, 1) < 9.95:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    return f"{rest} s" if not minutes else f"{minutes} min {rest} s" if rest else f"{minutes} min"


def shorten(question: str) -> str:
    """For lists. Some people paste whole logs into their question."""
    return question if len(question) <= 300 else question[:300].rstrip() + "…"


def _written(rows: list[Question]) -> list[Question]:
    """Those that came with an answer. Older ones nearly all did."""
    return [r for r in rows if r.result in (ANSWERED, GAPS, OLDER)]


def counts(rows: list[Question]) -> dict[str, int]:
    return dict(Counter(r.result for r in rows))


def overview(rows: list[Question], earlier: list[Question], days: int, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    rows, earlier = ([r for r in some if r.result != TOOL] for some in (rows, earlier))
    number, was = (counts([r for r in some if r.recorded]) for some in (rows, earlier))
    asked, asked_before = (sum(n.get(k, 0) for k in COUNTED) for n in (number, was))
    share = percent(number.get(ANSWERED, 0) + number.get(GAPS, 0), asked) if asked else None
    times, times_before = (sorted(r.seconds for r in _written(some)) for some in (rows, earlier))
    typical = median(times) if times else None
    return {
        "asked": asked, "older": sum(not r.recorded for r in rows), "share": share,
        "results": [{"result": k, "count": number.get(k, 0), "percent": percent(number.get(k, 0), asked)} for k in COUNTED],
        "others": [{"result": k, "count": number[k]} for k in (ASKED_BACK, STOPPED) if number.get(k)],
        "typical": typical, "slow": times[math.ceil(.9 * len(times)) - 1] if times else None, "written": len(times),
        "before": {
            "points": share - percent(was.get(ANSWERED, 0) + was.get(GAPS, 0), asked_before),
            "seconds": round(typical - median(times_before), 1) if times and len(times_before) >= ENOUGH else None,
        } if min(asked, asked_before) >= ENOUGH else None,
        "steps": _steps(rows), "kinds": _kinds(rows), "reasons": _reasons(rows), "missing": _missing(rows),
        **_chart(rows, days, now),
    }


def _steps(rows):
    """The average, because averages of the steps add up to the average of the whole."""
    recorded = [r.steps for r in rows if r.result in (ANSWERED, GAPS) and r.steps]
    seconds = {name: mean(steps.get(name, 0) for steps in recorded) for name in STEPS} if recorded else {}
    whole = sum(seconds.values())
    return [{"step": name, "seconds": value, "percent": 100 * value / whole} for name, value in seconds.items() if value]


def _kinds(rows):
    kinds: dict[str, list[float]] = {}
    for r in _written(rows):
        kinds.setdefault(r.kind, []).append(r.seconds)
    return [{"name": name, "count": len(times), "typical": median(times)}
            for name, times in sorted(kinds.items(), key=lambda kind: (kind[0] == "Other", -len(kind[1]), kind[0]))]


def _reasons(rows, most=6):
    known = [*REASONS]
    found = sorted(Counter((r.reason, r.result) for r in rows if r.reason).items(),
                   key=lambda item: (-item[1], known.index(item[0][0]) if item[0][0] in REASONS else len(known)))[:most]
    named = lambda reason: dict(zip(("title", "advice"), about(reason) or (reason.replace("_", " ").capitalize(), "The question's details say more.")))
    return [{"reason": reason, "result": result, "count": n, "share": 100 * n / found[0][1], **named(reason)}
            for (reason, result), n in found]


def _missing(rows, most=6):
    """Questions no document answers, however they were typed. The newest spelling is shown."""
    asked: dict[str, dict] = {}
    for r in rows:
        if r.result == NO_ANSWER and r.reason == "nothing_found":
            topic = asked.setdefault(" ".join(re.findall(r"\w+", r.question.casefold())), {"id": r.id, "question": r.question, "count": 0})
            topic["count"] += 1
    return sorted(asked.values(), key=lambda topic: -topic["count"])[:most]


def _chart(rows, days, now):
    if len(rows) <= MOST_MARKS:
        return {"every": "", "line": [], "points": [
            {"id": r.id, "at": r.at.isoformat(), "seconds": r.seconds, "result": r.result, "question": shorten(r.question)} for r in rows]}
    length, every = PARTS[days]
    parts: list[list[Question]] = [[] for _ in range(math.ceil(timedelta(days=days) / length))]
    for r in rows:
        parts[-1 - min(int((now - r.at) / length), len(parts) - 1)].append(r)
    line = []
    for n, part in enumerate(parts):
        times = [r.seconds for r in _written(part)]
        low, middle, high = quantiles(times, n=4, method="inclusive") if len(times) > 1 else (times * 3 or [None] * 3)
        line.append({"until": (now - length * (len(parts) - 1 - n)).isoformat(), "typical": middle, "low": low, "high": high,
                     "count": len(part), "results": counts(part)})
    return {"every": every, "line": line, "points": []}


def find(rows: list[Question], *, result: str = "", reason: str = "", words: str = "") -> list[Question]:
    words = words.casefold().strip()
    return [r for r in rows if (not result or r.result == result) and (not reason or r.reason == reason)
            and (words in r.question.casefold() or words in r.who.casefold())]
