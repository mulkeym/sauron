"""Optional real-browser coverage with every other host blocked.

Needs Playwright, like test_playground_markdown_browser.py; skipped without it.
"""
import io
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image

from src.admin.routes import templates

playwright = pytest.importorskip("playwright.sync_api")
ADMIN = Path(__file__).resolve().parents[2] / "src/admin"
PATIENCE = 60_000  # ms; a busy computer may draw only a few frames a second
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

        def open_template(template, answers=None, before="", slow=(), **context):
            """Files in ``slow`` don't arrive."""
            page, blocked, errors = browser.new_page(viewport={"width": 1200, "height": 1000}), [], []
            body = templates.get_template(template).render(**context)

            def route_request(route):
                url = urlsplit(route.request.url)
                if url.netloc != "sauron.test":
                    blocked.append(route.request.url)
                    route.abort()
                elif url.path.removeprefix("/admin/static/") in slow:
                    return
                elif url.path.startswith("/admin/static/"):
                    route.fulfill(path=str(ADMIN / "static" / url.path.removeprefix("/admin/static/")))
                elif url.path == "/admin/page":
                    route.fulfill(body=body, content_type="text/html")
                elif answer := (answers or {}).get(f"{url.path}?{url.query}") or (answers or {}).get(url.path):
                    route.fulfill(**(answer() if callable(answer) else answer))
                else:
                    route.fulfill(body="", content_type="text/html")
            page.set_default_timeout(PATIENCE)
            page.route("**/*", route_request)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.add_init_script(before)
            page.goto("http://sauron.test/admin/page", wait_until="commit" if slow else "load")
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
    page.get_by_role("button", name="Find what is missing").click()
    page.wait_for_selector("#metadata-status b")
    assert page.locator("#metadata-status").inner_text() == "7 documents updated"
    assert (blocked, errors) == ([], [])


def _open_graph(open_page, count=len(ENTITIES)):
    """Opens the knowledge graph and counts Cosmos's simulation steps in `steps`.

    The tests wait for steps, not seconds: how long a step takes depends on the computer.
    """
    page, blocked, errors = open_page(
        "knowledge_graph.html", entities=ENTITIES[:count], relationships=RELATIONSHIPS[:count - 1], personas=[],
        datasets=[], answers={"/admin/api/knowledge-graph/rebuild": {"json": {"running": False, "jobs": []}}})
    page.wait_for_function("cosmosGraph && cosmosGraph.isReady")
    page.evaluate("""() => {
        const config = cosmosGraph.config, onStep = config.onSimulationTick;
        window.steps = 0;
        config.onSimulationTick = (...args) => { window.steps++; onStep?.(...args); };
    }""")
    return page, blocked, errors


def _wait_for_step(page, step):
    page.wait_for_function("step => steps >= step", arg=step, timeout=2 * PATIENCE)


@pytest.mark.parametrize("view", ["cosmos", "3d"])
def test_knowledge_graph_draws_without_internet(open_page, view):
    page, blocked, errors = _open_graph(open_page)
    if view == "cosmos":
        _wait_for_step(page, 100)
    else:
        page.select_option("#kg-renderer", "3d")
        page.wait_for_selector("#graph-container canvas")
        deadline = time.monotonic() + PATIENCE / 1000
        while _drawn_share(page) <= 0.005 and time.monotonic() < deadline:
            page.wait_for_timeout(200)
    assert _drawn_share(page) > 0.005
    assert (blocked, errors) == ([], [])


@pytest.mark.parametrize("count", [1, 3, 18])
def test_cosmos_view_keeps_the_whole_graph_in_the_picture(open_page, count):
    page, _, errors = _open_graph(open_page, count)
    for step in (30, 100, 320):  # the page follows the graph for 300 steps
        _wait_for_step(page, step)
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
    page, _, errors = _open_graph(open_page)
    page.locator("#graph-container").hover()
    # Hold the simulation while the page still follows the graph, so the zoom always comes in time
    page.wait_for_function("steps >= 30 && (cosmosGraph.pause(), true)")
    before = page.evaluate("cosmosGraph.getZoomLevel()")
    page.mouse.wheel(0, -400)
    page.wait_for_function("before => cosmosGraph.getZoomLevel() > before * 1.4", arg=before)
    zoomed, step = page.evaluate("[cosmosGraph.getZoomLevel(), steps]")
    assert step < 200
    page.evaluate("cosmosGraph.unpause()")
    _wait_for_step(page, step + 50)  # the page would have adjusted the view five times
    assert page.evaluate("cosmosGraph.getZoomLevel()") == zoomed
    assert errors == []
