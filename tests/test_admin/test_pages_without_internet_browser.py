"""Optional real-browser coverage with every other host blocked.

Needs Playwright, like test_playground_markdown_browser.py; skipped without it.
"""
import io
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image

playwright = pytest.importorskip("playwright.sync_api")
ADMIN = Path(__file__).resolve().parents[2] / "src/admin"
ENTITIES = [{"name": f"Router {i}", "type": kind} for i, kind in
            enumerate(["organization", "person", "location", "concept", "artifact", "service"] * 3)]
RELATIONSHIPS = [{"source": "Router 0", "target": e["name"], "label": "connects"} for e in ENTITIES[1:]]


@pytest.fixture
def open_page():
    """Opens a rendered template; returns the page, blocked addresses and script errors."""
    with playwright.sync_playwright() as pw:
        executable = os.environ.get("SAURON_TEST_BROWSER")
        if not executable and not Path(pw.chromium.executable_path).exists():
            pytest.skip("Install Playwright Chromium or set SAURON_TEST_BROWSER")
        browser = pw.chromium.launch(executable_path=executable, headless=True, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
        env = Environment(loader=FileSystemLoader(ADMIN / "templates"), autoescape=select_autoescape())

        def open_template(template, answers=None, **context):
            page, blocked, errors = browser.new_page(viewport={"width": 1200, "height": 1000}), [], []
            body = env.get_template(template).render(**context)

            def route_request(route):
                url = urlsplit(route.request.url)
                if url.netloc != "sauron.test":
                    blocked.append(route.request.url)
                    route.abort()
                elif url.path.startswith("/admin/static/"):
                    route.fulfill(path=str(ADMIN / "static" / url.path.removeprefix("/admin/static/")))
                elif url.path == "/admin/page":
                    route.fulfill(body=body, content_type="text/html")
                elif url.path in (answers or {}):
                    route.fulfill(**answers[url.path])
                else:
                    route.fulfill(body="", content_type="text/html")
            page.route("**/*", route_request)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://sauron.test/admin/page")
            return page, blocked, errors
        yield open_template
        browser.close()


def _drawn_share(page):
    """How much of the graph area, without its rounded corners, differs from its background."""
    picture = Image.open(io.BytesIO(page.locator("#graph-container").screenshot())).convert("RGB")
    picture = picture.crop((20, 20, picture.width - 20, picture.height - 20))
    counts = sorted((count for count, _ in picture.getcolors(maxcolors=2 ** 24)), reverse=True)
    return 1 - counts[0] / (picture.width * picture.height)


def test_buttons_work_without_internet(open_page):
    page, blocked, errors = open_page("settings_maintenance.html", answers={
        "/admin/api/settings/backfill-metadata": {"body": "<b>7 documents updated</b>", "content_type": "text/html"}})
    page.get_by_role("button", name="Backfill Document Metadata").click(timeout=5000)
    page.wait_for_selector("#metadata-status b", timeout=5000)
    assert page.locator("#metadata-status").inner_text() == "7 documents updated"
    assert (blocked, errors) == ([], [])


@pytest.mark.parametrize("view", ["cosmos", "3d"])
def test_knowledge_graph_draws_without_internet(open_page, view):
    page, blocked, errors = open_page(
        "knowledge_graph.html", entities=ENTITIES, relationships=RELATIONSHIPS, personas=[], datasets=[],
        answers={"/admin/api/knowledge-graph/rebuild": {"json": {"running": False, "jobs": []}}})
    if view == "3d":
        page.select_option("#kg-renderer", "3d")
    page.wait_for_selector("#graph-container canvas", timeout=5000)
    page.wait_for_timeout(1500)
    assert _drawn_share(page) > 0.005
    assert (blocked, errors) == ([], [])


def _open_cosmos(open_page, count):
    page, _, errors = open_page(
        "knowledge_graph.html", entities=ENTITIES[:count], relationships=RELATIONSHIPS[:count - 1], personas=[],
        datasets=[], answers={"/admin/api/knowledge-graph/rebuild": {"json": {"running": False, "jobs": []}}})
    page.wait_for_function("cosmosGraph && cosmosGraph.isReady", timeout=5000)
    return page, errors


@pytest.mark.parametrize("count", [1, 3, 18])
def test_cosmos_view_keeps_the_whole_graph_in_the_picture(open_page, count):
    page, errors = _open_cosmos(open_page, count)
    for _ in range(3):  # it used to drift out of the picture after half a second
        page.wait_for_timeout(1000)
        width, height, places = page.evaluate("""() => {
            const at = cosmosGraph.getPointPositions(), places = [];
            for (let i = 0; i < at.length; i += 2) places.push(cosmosGraph.spaceToScreenPosition([at[i], at[i + 1]]));
            return [cosmosGraph.canvas.clientWidth, cosmosGraph.canvas.clientHeight, places];
        }""")
        assert len(places) == count
        assert all(0 < x < width and 0 < y < height for x, y in places)
        if count > 1:
            across, down = ([place[axis] for place in places] for axis in (0, 1))
            assert max((max(across) - min(across)) / width, (max(down) - min(down)) / height) > 0.5
    assert errors == []


def test_cosmos_view_leaves_a_zoom_by_the_user_alone(open_page):
    page, errors = _open_cosmos(open_page, 18)
    page.wait_for_timeout(500)
    page.locator("#graph-container").hover()
    page.mouse.wheel(0, -400)
    page.wait_for_timeout(300)
    zoomed = page.evaluate("cosmosGraph.getZoomLevel()")
    page.wait_for_timeout(1500)
    assert page.evaluate("cosmosGraph.getZoomLevel()") == zoomed
    assert errors == []
