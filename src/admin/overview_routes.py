"""The first page of the control panel and the list of questions."""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from src.admin import system_state
from src.audit import statistics
from src.audit.answers import ANSWERED, ASKED_BACK, FAILED, GAPS, NO_ANSWER, STOPPED
from src.auth.emergency import built_in_password
from src.branding import branded
from src.config import settings
from src.db.models import QueryActivity
from src.widgets import store as widgets

logger = logging.getLogger(__name__)
router = APIRouter()
AT_ONCE = 50

RESULTS = {  # As a label, in full, and what it means
    ANSWERED: ("Answered", "Answered", "Complete, with sources"),
    GAPS: ("With gaps", "Answered with gaps", "Something is missing, and the answer said so"),
    NO_ANSWER: ("No answer", "No answer found", "The documents didn't support an answer"),
    FAILED: ("Failed", "Failed", "The person got an error"),
    ASKED_BACK: ("Asked back", "Asked back", "Sauron needed to know more first"),
    STOPPED: ("Stopped", "Stopped", "The person didn't wait for the answer"),
    statistics.OLDER: ("Not recorded", "Not recorded", "Asked before Sauron recorded results"),
    statistics.TOOL: ("Tool call", "Tool call", "An agent used a tool. It answers no question by itself"),
}
STEPS = {"searching": "Searching the documents", "reading": "Checking what was found", "writing": "Writing", "checking": "Checking quotations"}


def _admin():
    """Late, because the routes module includes this one."""
    from src.admin import routes
    return routes


def _page(request: Request, name: str, **context):
    return _admin().templates.TemplateResponse(request, name, {
        "names": {k: v[0] for k, v in RESULTS.items()}, "full_names": {k: v[1] for k, v in RESULTS.items()},
        "meanings": {k: branded(v[2]) for k, v in RESULTS.items()}, "step_names": STEPS, "places": statistics.PLACES,
        "periods": statistics.PERIODS, "duration": statistics.duration, "shorten": statistics.shorten, "link": _link, **context})


def _link(path: str, days: int, place: str, **more) -> str:
    return f"{path}?{urlencode({k: v for k, v in {**more, 'days': days, 'from': place}.items() if v})}"


def _chosen(request: Request) -> tuple[int, str]:
    """Period and place from the address. Anything unknown means the usual ones."""
    days, place = request.query_params.get("days", ""), request.query_params.get("from", "")
    return int(days) if days.isdecimal() and int(days) in statistics.PERIODS else 7, place if place in statistics.PLACES else ""


async def _now(store) -> dict | None:
    try:
        return {**await system_state.right_now(store), "proposals": len(await store.list_proposals(status="pending"))}
    except Exception:
        logger.exception("The state of the system could not be read")
        return None


@router.get("/", response_class=HTMLResponse)
async def overview_page(request: Request):
    if redirect := _admin()._require_login(request):
        return redirect
    store, (days, place) = _admin().get_metadata_store(), _chosen(request)

    async def numbers():
        try:
            kept = settings.question_history_days  # Days that were deleted in part would compare badly.
            rows, earlier = await statistics.load(store, days, place, compare=not kept or kept >= 2 * days)
        except Exception:
            logger.exception("The recorded questions could not be read")
            return None, []
        questions = [r for r in rows if r.result != statistics.TOOL]
        return statistics.overview(rows, earlier, days), questions

    now, (about, questions) = await asyncio.gather(_now(store), numbers())
    return _page(request, "overview.html", known_password=settings.emergency_account and built_in_password(), now=now, about=about, latest=questions[:8], total=len(questions), days=days, place=place)


@router.get("/api/overview/now", response_class=HTMLResponse)
async def overview_now(request: Request):
    return _page(request, "overview_now.html", now=await _now(_admin().get_metadata_store()))


async def _questions(request: Request) -> dict:
    days, place = _chosen(request)
    asked = {name: request.query_params.get(name, "") for name in ("result", "reason", "words")}
    skip = request.query_params.get("skip", "")
    skip = int(skip) if skip.isdecimal() and len(skip) < 10 else 0
    rows, _ = await statistics.load(_admin().get_metadata_store(), days, place)
    questions = [r for r in rows if r.result != statistics.TOOL]
    found = statistics.find(rows if asked["result"] == statistics.TOOL else questions, **asked)
    fitting = statistics.find(rows, words=asked["words"])
    number = statistics.counts(fitting)
    return {"days": days, "place": place, **asked, "rows": found[skip:skip + AT_ONCE], "found": len(found),
            "next": skip + AT_ONCE if len(found) > skip + AT_ONCE else 0, "skip": skip,
            "reason_title": (statistics.about(asked["reason"]) or (asked["reason"],))[0],
            "tabs": [("", "All", sum(r.result != statistics.TOOL for r in fitting))] + [(k, RESULTS[k][0], number.get(k, 0)) for k in RESULTS if number.get(k) or k in statistics.COUNTED]}


@router.get("/questions", response_class=HTMLResponse)
async def questions_page(request: Request):
    if redirect := _admin()._require_login(request):
        return redirect
    return _page(request, "questions.html", kept=settings.question_history_days, **await _questions(request))


@router.get("/api/questions", response_class=HTMLResponse)
async def question_rows(request: Request):
    return _page(request, "question_rows.html", **await _questions(request))


@router.get("/api/questions/{number}", response_class=HTMLResponse)
async def question_details(request: Request, number: int):
    store, widget = _admin().get_metadata_store(), ""
    async with store.session_factory() as session:
        row = await session.get(QueryActivity, number)
    if row is None:
        raise HTTPException(status_code=404, detail="This question is no longer stored")
    if row.source == "widget":  # Of one that was deleted, only the name in its address is left.
        found = await widgets.by_slug(store, row.tool)
        widget = found.name if found else row.tool
    asked = statistics.question(row)
    steps, begun, whole = [], 0.0, sum(asked.steps.values())
    for name, seconds in asked.steps.items():
        steps.append({"step": name, "seconds": seconds, "from": round(100 * begun / whole, 2), "share": round(100 * seconds / whole, 2)})
        begun += seconds
    return _page(request, "question_details.html", asked=asked, widget=widget, steps=steps, groups=row.user_groups or [], sources=row.sources or [],
                 notes=row.notes or [], error=row.error, pictures=row.pictures or 0, why=statistics.about(asked.reason))
