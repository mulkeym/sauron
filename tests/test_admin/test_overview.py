"""The overview and the list of questions, with a real database and made-up questions."""
import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.admin import overview_routes, system_state
from src.db.metadata import MetadataStore
from src.db.models import QueryActivity

NOW = datetime.now(timezone.utc)
HOSTILE = '<img src=x onerror=alert(1)> "quoted" </script>'


@pytest.fixture
def panel(tmp_path, monkeypatch):
    """A signed-in client. ``panel.add`` records questions."""
    import asyncio

    from src.admin import routes
    from src.main import create_app
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/m.db")
    asyncio.run(store.init())
    monkeypatch.setattr(routes, "get_metadata_store", lambda: store)
    monkeypatch.setattr(system_state.model_health, "state", AsyncMock(return_value={"working": True, "since": None, "last_answer": None}))
    monkeypatch.setattr(system_state, "running_questions", lambda: [])
    token = routes._create_session()
    client = TestClient(create_app(), cookies={"sauron_session": token})

    def add(**about):
        async def save():
            row = QueryActivity(**{"source": "openai", "tool": "chat.completions", "username": "dana", "user_groups": ["engineers"],
                                   "query_text": "Which VLANs does the template use?", "strategy": "lookup", "duration_seconds": 40.0,
                                   "created_at": NOW - timedelta(hours=1), "result": "answered", "steps": {"searching": 10, "writing": 30}} | about)
            async with store.session_factory() as session:
                session.add(row)
                await session.commit()
                return row.id
        return asyncio.run(save())
    client.add, client.store = add, store
    yield client
    routes._active_sessions.discard(token)


def seen(html):
    """The text a person sees."""
    html = re.sub(r"<script.*?</script>|<title>.*?</title>", " ", html, flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def smuggled_pictures(html):
    """Every picture tag that isn't the eye of the page itself."""
    return re.findall(r'<img(?! src="/admin/static/eye\.svg\?v=[0-9a-f]{12}" alt="(?:Sauron)?" width="\d+" height="\d+">)[^>]*', html, re.I)


def chart(html):
    return json.loads(re.search(r'<script type="application/json" id="chart">(.*?)</script>', html, re.S)[1])


@pytest.mark.parametrize("path", ["/admin/", "/admin/questions"])
def test_pages_need_a_login(panel, path):
    panel.cookies.clear()
    assert panel.get(path, follow_redirects=False).headers["location"] == "/admin/login"


@pytest.mark.parametrize("path", ["/admin/api/overview/now", "/admin/api/questions", "/admin/api/questions/1"])
def test_parts_need_a_login(panel, path):
    panel.cookies.clear()
    assert panel.get(path).status_code == 401


def test_without_questions_nothing_is_claimed(panel):
    page = panel.get("/admin/")
    assert page.status_code == 200
    assert "Working" in page.text and "No questions in the last 7 days" in page.text
    assert "%" not in seen(page.text.split('id="numbers"')[1])


def test_shares_times_reasons_and_missing_topics(panel):
    for _ in range(7):
        panel.add()
    panel.add(result="gaps", reason="quotes_left_out", duration_seconds=100.0)
    panel.add(result="no_answer", reason="nothing_found", query_text="Which licence tier do routers need?")
    panel.add(result="failed", reason="model_unreachable", steps={"searching": 3})
    page = panel.get("/admin/")
    text = seen(page.text)
    assert "80% of 10 questions got an answer" in text
    assert "40 s Typical answer" in text
    assert "The model server didn't answer" in text.replace("&#39;", "'")
    assert "Which licence tier do routers need?" in text
    assert 'href="/admin/questions?reason=model_unreachable&amp;days=7"' in page.text
    assert 'href="/admin/questions?result=failed&amp;days=7"' in page.text
    assert len(chart(page.text)["points"]) == 10


def test_older_questions_are_named_and_not_counted(panel):
    panel.add(result=None, steps=None)
    text = seen(panel.get("/admin/").text)
    assert "0%" not in text and "1 older question" in text and "40 s Typical answer" in text


def test_a_comparison_with_the_days_before(panel):
    for n in range(10):
        panel.add(duration_seconds=30.0)
        panel.add(duration_seconds=50.0, created_at=NOW - timedelta(days=9), result="answered" if n > 1 else "failed")
    text = seen(panel.get("/admin/").text)
    assert "20 points more than the 7 days before" in text
    assert "20 s faster than the 7 days before" in text


@pytest.mark.parametrize("kept, compared", [(0, True), (14, True), (13, False), (90, True)])
def test_no_comparison_with_days_that_were_deleted_in_part(panel, monkeypatch, kept, compared):
    monkeypatch.setattr(overview_routes.settings, "question_history_days", kept)
    for n in range(10):
        panel.add()
        panel.add(created_at=NOW - timedelta(days=8), result="failed")
    assert ("than the 7 days before" in seen(panel.get("/admin/").text)) is compared


def test_period_and_place_are_kept_in_every_link(panel):
    panel.add(source="playground", tool="playground", created_at=NOW - timedelta(days=20))
    page = panel.get("/admin/?days=30&from=playground")
    assert "100% of 1 question got an answer" in seen(page.text)
    assert 'href="/admin/questions?result=answered&amp;days=30&amp;from=playground"' in page.text
    assert "No questions in the last 30 days" in panel.get("/admin/?days=30&from=openai").text
    assert panel.get("/admin/?days=abc&from=nowhere").status_code == 200


def test_many_questions_become_a_line_with_a_table(panel, monkeypatch):
    monkeypatch.setattr(overview_routes.statistics, "MOST_MARKS", 3)
    for hour in range(5):
        panel.add(created_at=NOW - timedelta(hours=7 * hour + 1))
    page = panel.get("/admin/")
    assert len(chart(page.text)["line"]) == 28 and not chart(page.text)["points"]
    assert "Show as a table" in page.text


def test_a_model_server_that_is_down_and_waiting_proposals(panel, monkeypatch):
    monkeypatch.setattr(system_state.model_health, "state", AsyncMock(
        return_value={"working": False, "since": NOW.timestamp(), "last_answer": NOW.timestamp()}))
    part = panel.get("/admin/api/overview/now")
    assert "The model server isn't answering" in part.text and "/admin/settings/models" in part.text
    assert "<html" not in part.text


def test_the_overview_opens_when_the_questions_cannot_be_read(panel, monkeypatch):
    monkeypatch.setattr(overview_routes.statistics, "load", AsyncMock(side_effect=RuntimeError("db")))
    page = panel.get("/admin/")
    assert page.status_code == 200 and "The questions could not be read" in page.text and "Model server" in page.text


def test_the_list_filters_and_searches(panel):
    panel.add(query_text="Alpha")
    panel.add(query_text="Beta", result="failed", reason="too_slow", username="bram")
    panel.add(query_text="search", source="mcp", tool="list_documents", result=None)
    everything = panel.get("/admin/questions").text
    assert "Alpha" in everything and "Beta" in everything and "list_documents" not in everything
    for query, shown, hidden in (("result=failed", "Beta", "Alpha"), ("reason=too_slow", "Beta", "Alpha"), ("words=alp", "Alpha", "Beta"),
                                 ("words=BRAM", "Beta", "Alpha"), ("result=tool", "list_documents", "Beta")):
        for path in ("/admin/questions", "/admin/api/questions"):
            text = panel.get(f"{path}?{query}").text
            assert shown in text and hidden not in text, (path, query)
    assert "No question matches" in panel.get("/admin/api/questions?words=zzz").text


def test_long_lists_come_in_parts(panel, monkeypatch):
    monkeypatch.setattr(overview_routes, "AT_ONCE", 2)
    for n in range(5):
        panel.add(query_text=f"Question {n}", created_at=NOW - timedelta(minutes=5 - n))
    first = panel.get("/admin/questions?result=answered").text
    assert re.findall(r"Question \d", seen(first)) == ["Question 4", "Question 3"]
    more = re.search(r'hx-get="(/admin/api/questions\?[^"]*skip=2[^"]*)"', first)[1].replace("&amp;", "&")
    assert "result=answered" in more
    assert re.findall(r"Question \d", seen(panel.get(more).text)) == ["Question 2", "Question 1"]
    assert "skip=" not in panel.get(more.replace("skip=2", "skip=4")).text


def test_details_of_an_answer(panel):
    number = panel.add(result="gaps", reason="quotes_left_out", notes=["2 quotations were left out"], pictures=1,
                       sources=[{"name": "Address plan.pdf", "pages": [[2, 6], [9, 9]]}, {"name": "Notes.txt", "pages": []}])
    text = seen(panel.get(f"/admin/api/questions/{number}").text)
    for part in ("Answered with gaps", "A quotation wasn't found", "dana, in Open WebUI", "engineers", "Looking something up", "Searching the documents 10 s",
                 "Writing 30 s", "Address plan.pdf pages 2 to 6, 9", "2 quotations were left out"):
        assert part in text.replace("&#39;", "'"), part


def test_details_of_a_failure_and_of_an_older_question(panel):
    failed = panel.get(f"/admin/api/questions/{panel.add(result='failed', reason='model_error', error='HTTP 500 from the server')}").text
    assert "HTTP 500 from the server" in failed
    assert "wasn't recorded" in panel.get(f"/admin/api/questions/{panel.add(result=None, steps=None)}").text.replace("&#39;", "'")
    assert panel.get("/admin/api/questions/9999").status_code == 404


def test_what_people_type_is_shown_as_text(panel):
    number = panel.add(query_text=HOSTILE, username=HOSTILE, result="no_answer", reason="nothing_found", notes=[HOSTILE], error=HOSTILE,
                       user_groups=[HOSTILE], sources=[{"name": HOSTILE, "pages": []}])
    for path in ("/admin/", "/admin/questions", f"/admin/api/questions/{number}", "/admin/questions?words=%22%3E%3Cimg%20src%3Dx%3E"):
        assert not smuggled_pictures(panel.get(path).text), path
    assert chart(panel.get("/admin/").text)["points"][0]["question"] == HOSTILE


def test_a_pasted_log_is_short_in_lists_and_whole_in_the_details(panel):
    log = "Why does this fail? " + "line " * 200 + "the end"
    number = panel.add(query_text=log, result="no_answer", reason="nothing_found")
    for path in ("/admin/", "/admin/questions"):
        text = panel.get(path).text
        assert "Why does this fail?" in text and "the end" not in text, path
    details = panel.get(f"/admin/api/questions/{number}").text
    assert "The whole question" in details and f'data-ask-again="{log}"' in details
    assert "Why does this" in panel.get("/admin/questions?words=the%20end").text


def test_how_long_questions_are_kept_is_said(panel, monkeypatch):
    monkeypatch.setattr(overview_routes.settings, "question_history_days", 30)
    assert "kept for 30 days" in panel.get("/admin/questions").text
    assert "What Sauron learned from questions" in seen(panel.get("/admin/questions").text), "that isn't deleted with them"
    monkeypatch.setattr(overview_routes.settings, "question_history_days", 0)
    assert "never deleted" in panel.get("/admin/questions").text
