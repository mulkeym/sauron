"""Optional real-browser coverage of what the scripts of the control panel do."""
import re
from types import SimpleNamespace

import pytest

from tests.test_admin.test_overview import panel  # noqa: F401  (a fixture)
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
    assert page.locator('img:not([src^="/admin/static/eye.svg"])').count() == 0 and page.title() == "Knowledge graph - Sauron"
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


@pytest.mark.parametrize("slow", [(), ("vendor/3d-force-graph.min.js", "vendor/cosmos-graph.min.js")], ids=["", "before_the_drawing_libraries_are_there"])
def test_only_incomplete_documents_are_built_again(open_page, slow):
    asked = []
    lacking = [({"filename": HOSTILE}, {"missing": 2, "parts": 6, "reason": HOSTILE}), ({"filename": "b.pdf"}, {"missing": 4, "parts": 4, "reason": ""})]
    page, _, errors = open_page(
        "knowledge_graph.html", entities=[], relationships=[], personas=[], datasets=[], lacking=lacking, slow=slow,
        answers={"/admin/api/knowledge-graph/rebuild?only=incomplete": lambda: asked.append("incomplete") or {"json": {"queued": 2, "job_ids": ["1", "2"]}},
                 "/admin/api/knowledge-graph/rebuild": lambda: {"json": {"running": bool(asked), "jobs": [
                     {"filename": "b.pdf", "status": "queued", "error": "", "progress": "", "warnings": []}] if asked else []}}})
    assert page.locator("tbody tr", has_text="2 of 6 parts").count() == 1 and page.locator("tbody tr", has_text="All of it").count() == 1
    page.get_by_role("button", name="Complete them").click()
    page.locator("#kg-complete-message", has_text="0 of 1 documents are done.").wait_for()
    assert asked == ["incomplete"]
    assert page.locator("#kg-rebuild-button").is_disabled() and page.locator("#kg-complete-button").is_disabled() and errors == []


def _backups(open_page, asked, **answers):
    row = '<table><tr><td>sauron-backup-1.tar.gz <button type="button" hx-post="/admin/api/backup/delete/1" hx-target="#backup-list" hx-confirm="Delete it?">Delete</button></td></tr></table>'
    return open_page("settings_maintenance.html", answers={
        "/admin/api/backup/list": lambda: asked.append("list") or _html(row),
        "/admin/api/backup/status": {"status": 204},
        "/admin/api/backup/delete/1": lambda: asked.append("deleted") or _html("No backups yet."), **answers})


def test_a_list_that_renews_itself_waits_for_the_answer(open_page):
    asked = []
    page, _, errors = _backups(open_page, asked)
    page.wait_for_function("document.querySelector('#backup-list button')")
    box = _asks(page, "Delete")
    before = asked.count("list")
    page.wait_for_timeout(5600)  # The list renews itself every 5 seconds.
    assert asked.count("list") == before
    box.get_by_role("button", name="Yes").click()
    page.wait_for_function("document.querySelector('#backup-list').innerText.includes('No backups')")
    assert "deleted" in asked and errors == []


def test_what_was_typed_survives_the_end_of_a_session(open_page):
    over = {"status": 401, "json": {"detail": "Not signed in"}}
    page, _, errors = _backups(open_page, [], **{"/admin/api/backup/status": over, "/admin/api/settings/reconcile": over})
    box = page.locator("dialog#sure")
    box.wait_for()  # Something that renews itself noticed.
    assert "signed out" in box.inner_text()
    box.get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(1500)
    assert not box.is_visible() and page.url.endswith("/admin/page"), "said once, and what is typed on the page stays"
    page.get_by_role("button", name="Look for them").click()
    box.wait_for()
    page.context.route("**/admin/", lambda route: route.fulfill(**_html("Sign in here")))
    with page.context.expect_page() as other:
        box.get_by_role("button", name="Sign in").click()
    other.value.get_by_text("Sign in here").wait_for()
    assert page.url.endswith("/admin/page") and errors == []


def test_a_search_is_kept_when_a_result_is_chosen(panel, open_page):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as other:  # Playwright's loop runs in this one.
        for about in ({"query_text": "Renew the certificates"}, {"query_text": "Certificates of the hub", "result": "failed"},
                      {"query_text": "Address plan"}, {"query_text": "Add a branch"}):
            other.submit(panel.add, **about).result()
    page, _, errors = open_page("backups.html", backups=[])

    def answer(route):
        reply = panel.get(route.request.url.replace("http://sauron.test", ""))
        route.fulfill(status=reply.status_code, body=reply.content, content_type=reply.headers.get("content-type", ""))
    page.route("**/*", answer)
    page.goto("http://sauron.test/admin/questions")
    page.fill("#words", "certif")
    page.wait_for_function("document.querySelectorAll('tr[data-question]').length === 2")
    results = page.get_by_role("navigation", name="Result")
    assert " ".join(results.inner_text().split()).startswith("All 2 Answered 1")
    assert page.evaluate("document.activeElement.id") == "words"
    results.get_by_role("link", name="Answered").click()
    page.wait_for_load_state()
    assert page.input_value("#words") == "certif" and page.locator("tr[data-question]").count() == 1
    page.get_by_role("navigation", name="Period").get_by_role("link", name="30 days").click()
    page.wait_for_load_state()
    assert page.input_value("#words") == "certif" and errors == []


def test_someone_who_finds_a_diagram_is_told_to_check_it(open_page):
    found = {"content_url": "/api/v1/documents/d/figures/f", "figure_id": "f", "filename": "Routing design.pdf", "caption": "Failover"}
    page, _, errors = open_page("diagrams.html", answers={
        "/admin/api/figures/search": {"json": [found]}, "/admin/api/figures/documents": {"json": []}})
    page.fill("#diagram-query", "failover")
    page.get_by_role("button", name="Search").click()
    page.wait_for_function("document.querySelector('#diagram-status').textContent.includes('One picture fits')")
    assert "Check the source and the site or version" in page.locator("#diagram-status").inner_text()


def _models(open_page, **changed):
    from src.config import settings
    values = settings.model_dump() | {"embedding_mode": "local", "rerank_mode": "local"} | changed
    return open_page("settings_models.html", settings=values, saved_keys={"embedding_api_key"}, active="models", answers={
        "/admin/api/settings/list-rerank-models": _html('<select name="rerank_api_model" id="rerank_api_model"><option value="big" selected>big</option></select>'),
        "/admin/api/settings/test-reranker": _html('<span class="status-ok">big works.</span>')})


def test_what_a_model_needs_is_shown_for_where_it_runs(open_page):
    page, _, errors = _models(open_page)
    assert page.locator("#embedding_batch_size").is_visible() and not page.locator("#embedding_api_url").is_visible()
    page.select_option("#embedding_mode", "api")
    assert page.locator("#embedding_api_url").is_visible() and not page.locator("#embedding_batch_size").is_visible()
    assert not page.locator("#rerank_api_url").is_visible(), "each list only counts for its own fields"
    page.select_option("#rerank_mode", "api")
    page.select_option("#embedding_mode", "local")
    assert page.locator("#rerank_api_url").is_visible() and page.locator("#embedding_batch_size").is_visible()
    assert not page.locator("#embedding_api_url").is_visible() and errors == []


def test_a_model_from_the_list_is_the_one_that_is_tested(open_page):
    page, _, errors = _models(open_page, rerank_mode="api", rerank_api_url="http://ranks/v1", rerank_api_model="")
    page.locator("#rerank_api_url").locator("..").get_by_role("button", name="List its models").click()
    page.wait_for_selector("select#rerank_api_model")
    with page.expect_request("**/test-reranker") as asked:
        page.get_by_role("button", name="Test the reranker").click()
    assert "rerank_api_model=big" in asked.value.post_data and "ranks" in asked.value.post_data
    page.get_by_text("big works.").wait_for()
    assert errors == []


def test_how_the_models_are_doing_is_said_in_its_own_place(open_page):
    """The form names the place for what saving says, and everything in the form inherits that."""
    from src.config import settings
    page, _, errors = open_page("settings_models.html", settings=settings.model_dump(), saved_keys=set(), active="models", answers={
        "/admin/api/settings/index-status": _html("Stored for one model."), "/admin/api/settings/embedding-status": _html("The worker sleeps.")})
    for text in ("Stored for one model.", "The worker sleeps."):
        page.get_by_text(text).wait_for()
        assert text not in page.locator("#save-status").inner_text()
    assert page.locator("#save-status").inner_text() == "" and errors == []
