"""Optional real-browser coverage of what the scripts of the control panel do."""
import re
from types import SimpleNamespace

from tests.test_admin.test_pages_without_internet_browser import _open_graph, open_page  # noqa: F401  (a fixture)

HOSTILE = '<img src=x onerror="document.title = 1">'
PERSONA = SimpleNamespace(name="ann", display_name="Ann", role="Engineer", groups=["ops"], active=True)


def _html(body, status=200):
    return {"body": body, "status": status, "content_type": "text/html"}


def _asks(page, name):
    box = page.locator("dialog#sure")
    page.get_by_role("button", name=name, exact=True).click()
    box.wait_for()
    return box


def _security(open_page, answers):
    return open_page("settings_security.html", answers=answers, personas=[PERSONA], acl_groups=[], api_apps=[], api_keys_by_app={}, acl_usage={},
                     settings=SimpleNamespace(admin_username="admin"), section="security", fields=[], groups=[], values={})


def test_deleting_asks_first(open_page):
    asked = []
    page, _, errors = _security(open_page, {"/admin/api/personas/ann": lambda: asked.append(1) or _html("")})
    box = _asks(page, "Delete")
    assert "Ann" in box.inner_text()
    box.get_by_role("button", name="Cancel").click()
    box = _asks(page, "Delete")
    page.keyboard.press("Escape")
    page.wait_for_function("!document.querySelector('#sure').open")
    assert asked == [] and page.get_by_text("Engineer").count() == 1
    _asks(page, "Delete").get_by_role("button", name="Delete").click()
    page.wait_for_function("!document.body.innerText.includes('Engineer')")
    assert asked == [1] and errors == []


def test_what_went_wrong_is_said(open_page):
    page, _, errors = _security(open_page, {"/admin/api/personas/ann/edit": {"status": 500, "body": "oops"}})
    box = _asks(page, "Edit")
    assert "did not work" in box.inner_text()
    box.get_by_role("button", name="Close").click()
    assert page.get_by_text("Engineer").count() == 1 and errors == []


def test_a_refusal_is_shown(open_page):
    page, _, errors = open_page("settings_maintenance.html", answers={
        "/admin/api/settings/backfill-metadata": _html('<span class="status-err">A number is needed.</span>', 422)})
    page.get_by_role("button", name="Find what is missing").click()
    page.wait_for_selector("#metadata-status .status-err")
    assert not page.locator("dialog#sure").is_visible() and errors == []


def _playground(open_page, *states):
    states = list(states)
    return open_page("playground.html", personas=[], datasets=[], uncovered_groups=[], answers={
        "/admin/api/playground/start": {"json": {"query_id": "q"}},
        "/admin/api/playground/status/q": lambda: {"json": states.pop(0) if len(states) > 1 else states[0]}})


def test_the_steps_of_a_question_can_be_followed(open_page):
    first = {"step": "cache_check", "time": 0.2, "detail": "<p>Nothing was saved.</p>"}
    chosen = {"step": "classify", "time": 1.5, "detail": "<p>A lookup.</p>"}
    page, _, errors = _playground(
        open_page, {"step": "classify", "completed_steps": [first], "active_substep": "asking the model"},
        *[{"step": "retrieve", "completed_steps": [first, chosen], "active_substep": ""}] * 6,
        {"step": "complete", "completed_steps": [first, chosen], "result_html": '<article class="result-card"><div class="result-answer">Use **VLAN 20**.</div></article>'})
    page.fill("#play_question", "Which VLAN?")
    page.click("#ask-btn")
    page.get_by_text("Choose how to search: asking the model").wait_for()
    assert page.locator("#ask-btn").is_disabled()
    page.get_by_text("Choose how to search", exact=True).click()  # a finished step opens while others run
    assert page.get_by_text("A lookup.").is_visible()
    running = page.locator(".trace .running")
    assert [re.sub(r"\s*[\d.]+ s$", "", text) for text in running.all_inner_texts()] == ["Find passages", "Look in the knowledge graph"]
    assert not page.get_by_text("Look in tables").is_visible()
    page.locator("#play-results strong", has_text="VLAN 20").wait_for()
    assert page.locator("#ask-btn").is_enabled() and not page.locator("#play-progress").is_visible()
    assert errors == []


def test_a_question_that_fails_says_why(open_page):
    page, _, errors = _playground(open_page, {"step": "error", "error": f"The model does not answer. {HOSTILE}\nTraceback: line 1", "completed_steps": []})
    page.fill("#play_question", "Which VLAN?")
    page.click("#ask-btn")
    page.locator("#play-results .status-err").wait_for()
    assert HOSTILE in page.locator("#play-results .status-err").inner_text()
    assert not page.get_by_text("Traceback").is_visible()
    assert page.locator("#play-results img").count() == 0 and errors == []


def test_other_groups_are_asked_for_only_when_chosen(open_page):
    page, _, errors = _playground(open_page, {"step": "error", "error": "x", "completed_steps": []})
    assert not page.locator("#play_custom_groups").is_visible()
    page.select_option("#play_user", "__custom__")
    page.fill("#play_question", "Which VLAN?")
    page.click("#ask-btn")
    assert "Enter the groups" in page.locator("#play-results").inner_text()
    assert page.locator("#play_custom_groups").is_visible() and errors == []


def test_another_drawing_of_the_graph_ends_the_one_before(open_page):
    page, _, errors = _open_graph(open_page)
    page.evaluate("() => { window.before = cosmosGraph; window.ended = 0; const end = before.destroy; before.destroy = function () { ended++; return end.call(this); }; }")
    page.select_option("#kg-filter", "person")
    page.wait_for_function("cosmosGraph !== before && cosmosGraph.isReady")
    assert page.evaluate("[ended, document.querySelectorAll('#graph-container canvas').length]") == [1, 1]
    page.fill("#kg-search", "nothing like it")
    page.get_by_text("Nothing fits.").wait_for()
    assert errors == []


def test_names_in_the_graph_are_text(open_page):
    page, _, errors = open_page(
        "knowledge_graph.html", entities=[{"name": HOSTILE, "type": HOSTILE}, {"name": "Router", "type": "device"}],
        relationships=[{"source": "Router", "target": HOSTILE, "label": HOSTILE}], personas=[], datasets=[],
        answers={"/admin/api/knowledge-graph/rebuild": {"json": {"running": False, "jobs": []}}})
    page.wait_for_function("cosmosGraph && cosmosGraph.isReady")
    page.evaluate("() => { cosmosGraph.config.onClick(0); cosmosGraph.config.onPointMouseOver(0); }")
    assert page.locator("#detail-title").inner_text() == HOSTILE
    assert page.locator("#detail-table tbody").inner_text().split("\t") == ["Router", HOSTILE]
    assert HOSTILE in page.locator("#graph-tip").inner_text()
    assert page.locator("img").count() == 0 and page.title() == "Knowledge graph - Sauron"
    assert errors == []


def test_a_browser_without_3d_graphics_still_gets_the_names(open_page):
    page, _, errors = open_page(
        "knowledge_graph.html", entities=[{"name": "Router", "type": "device"}], relationships=[], personas=[], datasets=[],
        before="HTMLCanvasElement.prototype.getContext = () => null; delete navigator.__proto__.gpu;",
        answers={"/admin/api/knowledge-graph/rebuild": {"json": {"running": True, "jobs": [
            {"filename": "a.pdf", "status": "queued", "error": "", "progress": "", "warnings": []}]}}})
    page.get_by_text("0 of 1 documents are done.").wait_for()  # the rest of the page works
    assert "can't draw" in page.locator("#graph-status").inner_text()
    page.get_by_text("All names as a table").click()
    assert page.get_by_role("cell", name="Router").is_visible()
    page.select_option("#kg-renderer", "3d")
    assert "can't draw" in page.locator("#graph-status").inner_text() and errors == []
