"""Optional real-browser coverage of choosing which part of the own picture is shown, with Sauron itself behind the page."""
import io
import os
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from PIL import Image, ImageChops

from src import branding
from tests.test_admin.test_branding import PAGE, colors, halves, kept, shown, solid  # noqa: F401  (a fixture)
from tests.test_admin.test_overview import TOKEN, panel  # noqa: F401  (a fixture)

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def opened(panel):  # noqa: F811
    """Opens the page; returns it and its script errors."""
    server = uvicorn.Server(uvicorn.Config(panel.app, host="127.0.0.1", port=0, log_level="error", lifespan="off"))
    running = threading.Thread(target=server.run, daemon=True)
    running.start()
    while not server.started:
        assert running.is_alive()
        time.sleep(.02)
    home = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    with playwright.sync_playwright() as pw:
        executable = os.environ.get("SAURON_TEST_BROWSER")
        if not executable and not Path(pw.chromium.executable_path).exists():
            pytest.skip("Install Playwright Chromium or set SAURON_TEST_BROWSER")
        browser = pw.chromium.launch(executable_path=executable, headless=True)
        context = browser.new_context(viewport={"width": 1200, "height": 1400}, device_scale_factor=2)
        context.add_cookies([{"name": "sauron_session", "value": TOKEN, "url": home}])
        page, errors = context.new_page(), []
        page.set_default_timeout(20_000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(home + PAGE)
        yield page, errors
        browser.close()
    server.should_exit = True
    running.join(10)


def choose(page, picture):
    _, data, _ = picture["picture"]
    page.set_input_files("#picture", {"name": "picture.png", "mimeType": "image/png", "buffer": data})
    page.locator("#cropper").wait_for()


def save(page):
    with page.expect_navigation():
        page.get_by_role("button", name="Save changes").click()
    page.get_by_text("Your picture is in use").wait_for()


def preview(page):
    """What the page promises for the sign-in page."""
    import base64
    address = page.evaluate("document.querySelector('[data-size=\"96\"]').toDataURL()")
    return Image.open(io.BytesIO(base64.b64decode(address.split(",")[1]))).convert("RGBA")


def same(one, other):
    """Two pictures show the same, except for how their edges are smoothed."""
    one, other = (Image.alpha_composite(Image.new("RGBA", (48, 48), "white"), image.resize((48, 48))).convert("L") for image in (one, other))
    return sum(ImageChops.difference(one, other).histogram()[40:]) < 48 * 48 * .04


def drag(page, x, y):
    box = page.locator("#crop").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 130)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 + x, box["y"] + 130 + y, steps=4)
    page.mouse.up()


def test_the_part_that_was_dragged_into_the_square_is_saved(opened):
    page, errors = opened
    assert not page.locator("#cropper").is_visible(), "the eye can't be cut"
    choose(page, halves())
    assert colors(preview(page)) == {"red", "blue"}, "a photo begins with its middle"
    drag(page, -400, 0)
    promised = preview(page)
    assert colors(promised) == {"blue"}
    save(page)
    assert colors(shown()) == {"blue"} and same(promised, shown()) and errors == []


def test_all_of_it_can_be_shown_and_it_can_be_zoomed(opened):
    page, errors = opened
    choose(page, halves())
    page.get_by_role("button", name="Show all of it").click()
    assert solid(preview(page)) == (0, 48, 192, 144)
    page.locator("#zoom").fill("100")
    assert page.input_value("#part").split(",")[2] == "0.1250"
    page.get_by_role("button", name="Fill the square").click()
    assert page.input_value("#part") == "0.2500,0.0000,0.5000"
    page.locator("#crop").focus()
    for _ in range(12):
        page.keyboard.press("Shift+ArrowRight")
    assert colors(preview(page)) == {"blue"} and page.input_value("#part") == "0.5000,0.0000,0.5000", "not beyond the edge"
    save(page)
    assert colors(shown()) == {"blue"} and errors == []


def test_the_picture_in_use_can_be_cut_again(opened):
    page, errors = opened
    choose(page, halves())
    save(page)
    first = branding.version()
    page.locator("#cropper").wait_for()
    assert page.input_value("#part") == "" and same(preview(page), shown())
    page.fill("#brand_name", "Acme")
    save(page)
    assert branding.version() == first, "what nobody moved stays as it is"
    page.locator("#cropper").wait_for()
    drag(page, 400, 0)
    save(page)
    assert colors(shown()) == {"red"} and branding.version() != first
    page.locator("#cropper").wait_for()
    assert same(preview(page), shown()) and errors == []


def _logo():
    logo, made = Image.new("RGBA", (800, 400), (0, 0, 0, 0)), io.BytesIO()
    logo.paste("navy", (250, 50, 650, 150))
    logo.save(made, "PNG")
    return {"picture": ("logo.png", made.getvalue(), "image/png")}


def _from_a_camera():
    turned = Image.Exif()
    turned[0x0112] = 6
    return halves("JPEG", (1600, 700), exif=turned)


@pytest.mark.parametrize("picture", [_logo, _from_a_camera])
def test_the_page_and_sauron_begin_with_the_same_part(opened, picture):
    page, errors = opened
    choose(page, picture())
    promised, sent = preview(page), page.input_value("#part")
    branding.keep(branding.opened(picture()["picture"][1]))
    assert same(promised, shown())
    assert [float(share) for share in sent.split(",")] == pytest.approx([float(share) for share in branding.part().split(",")], abs=.002) and errors == []


def test_a_file_that_is_no_picture_is_said_at_once(opened):
    page, errors = opened
    page.set_input_files("#picture", {"name": "a.png", "mimeType": "image/png", "buffer": b"no picture"})
    page.get_by_text("This can't be read as a picture.").wait_for()
    assert not page.locator("#cropper").is_visible()
    choose(page, halves())
    assert not page.get_by_text("This can't be read as a picture.").is_visible()
    save(page)
    page.get_by_label("Use the eye again").check()
    assert not page.locator("#cropper").is_visible() and page.input_value("#part") == ""
    page.get_by_label("Use the eye again").uncheck()
    page.locator("#cropper").wait_for()
    assert errors == []


def test_the_frame_follows_the_computer_into_the_dark(opened):
    page, errors = opened
    choose(page, _logo())

    def edge():
        return page.evaluate("[...document.getElementById('crop').getContext('2d').getImageData(20, 20, 1, 1).data]")[0]
    page.emulate_media(color_scheme="light")
    page.wait_for_function("document.documentElement.dataset.theme === 'light'")
    light = edge()
    page.emulate_media(color_scheme="dark")
    page.wait_for_function("document.documentElement.dataset.theme === 'dark'")
    assert light > 200 and edge() < 60 and errors == []
