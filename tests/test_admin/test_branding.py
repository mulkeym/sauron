"""An organization's own name and picture take the place of Sauron's, wherever people see them."""
import io
import re
from html import unescape
from pathlib import Path

import pytest
from PIL import Image

from src import branding
from src.admin import settings_catalog as catalog
from src.config import Settings, settings
from tests.test_admin.test_overview import panel  # noqa: F401  (a fixture)
from tests.test_admin.test_shell import MENU, UNDER_SETTINGS, a_graph  # noqa: F401  (a fixture)

SRC = Path(branding.__file__).parent
PAGE, FORM = "/admin/settings/branding", "/admin/api/settings/branding"
SAME = {"origin": "http://testserver"}


def drawing(size=(600, 300), color=(200, 30, 30, 255), kind="PNG"):
    made = io.BytesIO()
    Image.new("RGB" if kind == "JPEG" else "RGBA", size, color[:3] if kind == "JPEG" else color).save(made, kind)
    return made.getvalue()


@pytest.fixture(autouse=True)
def kept(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(branding, "PLACE", tmp_path / "branding/picture.png")
    for name in ("brand_name", "brand_line"):
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    branding.forget()
    yield
    branding.forget()


@pytest.fixture
def named(monkeypatch):
    monkeypatch.setattr(settings, "brand_name", "Acme & Sons' Library")


def save(panel, files=None, **fields):
    return panel.post(FORM, data={"brand_name": "Sauron", "brand_line": ""} | fields, files=files, headers=SAME, follow_redirects=False)


def words(html):
    """All text and all labels of a page, without the names of files, fields and addresses."""
    html = re.sub(r"<script(?![^>]*json).*?</script>|<code>.*?</code>|(?:href|src|name|id|value|action|hx-\w+)=\"[^\"]*\"", " ", html, flags=re.S)
    return html


@pytest.mark.parametrize("path", [*MENU, *UNDER_SETTINGS, PAGE, "/admin/login"])
def test_no_page_of_the_control_panel_says_sauron_any_more(panel, named, path):
    if path == "/admin/login":
        panel.cookies.clear()
    page = panel.get(path).text
    assert "Acme &amp; Sons&#39; Library" in re.search("<title>.*?</title>", page, re.S)[0]
    assert "Structured" not in page
    left = re.findall(r".{0,60}(?<![\w-])(?:Sauron|SAURON)(?![\w-]).{0,40}", words(page))
    # There it says whose name comes back or is replaced, and who wrote the first version in the file with the profiles.
    assert len(left) == {PAGE: 2, "/admin/settings/advanced": 1}.get(path, 0) or all('"author": "Sauron"' in text for text in left), left


def test_the_name_counts_at_once_and_goes_back(panel):
    assert save(panel, brand_name="Acme Library", brand_line="Answers from our documents").status_code == 303
    page = panel.get("/admin/").text
    assert "<strong>Acme Library</strong>" in page and "Answers from our documents" in page and "How well Acme Library is answering" in page
    assert save(panel, brand_name=" ", brand_line="").status_code == 303
    page = panel.get("/admin/").text
    assert "<strong>SAURON</strong>" in page and "<b>S</b>tructured" in page and "How well Sauron is answering" in page


@pytest.mark.parametrize("name", ["<b>x</b>", 'a"b', "a{b}", "a\\b", "a\nb", "x" * 41])
def test_a_name_that_could_break_a_page_is_refused_and_kept_in_the_field(panel, name):
    answer = save(panel, brand_name=name)
    assert answer.status_code == 422 and "brand_name-problem" in answer.text and settings.brand_name == "Sauron"
    assert "<b>x</b>" not in answer.text


def test_a_picture_takes_the_place_of_the_eye_everywhere(panel):
    assert save(panel, files={"picture": ("logo.png", drawing(), "image/png")}).status_code == 303
    page = panel.get("/admin/").text
    shown = re.findall(r'(/admin/static/brand\.png\?v=\w{12})"', page)
    assert len(shown) >= 4 and len(set(shown)) == 1 and "eye." not in page
    panel.cookies.clear()
    answer = panel.get(shown[0])
    assert answer.headers["content-type"] == "image/png" and "immutable" in answer.headers["cache-control"]
    made = Image.open(io.BytesIO(answer.content))
    assert made.size == (512, 512) and made.mode == "RGBA"
    assert made.getextrema() == ((200, 200), (30, 30), (30, 30), (255, 255)), "a photo fills the square"
    assert panel.get("/favicon.ico").content == answer.content
    assert shown[0] in panel.get("/admin/login").text


def test_another_picture_has_another_address_and_the_eye_can_come_back(panel):
    save(panel, files={"picture": ("a.png", drawing(), "image/png")})
    first = branding.version()
    save(panel, files={"picture": ("b.jpg", drawing(color=(0, 90, 0, 255), kind="JPEG"), "image/jpeg")})
    assert branding.version() not in (first, None)
    branding.forget()
    assert branding.version() not in (first, None), "it is still there after a restart"
    save(panel)
    assert branding.version(), "saving something else keeps it"
    save(panel, picture_back="true")
    assert branding.version() is None and "/admin/static/eye.svg?v=" in panel.get("/admin/").text
    assert panel.get("/admin/static/brand.png").status_code == 404


SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.mark.parametrize("name, data, said", [
    ("logo.svg", SVG, "PNG, JPEG or WebP"), ("logo.png", SVG, "PNG, JPEG or WebP"), ("logo.png", drawing()[:200], "PNG, JPEG or WebP"),
    ("large.png", b"\x89PNG" + b"0" * (branding.LARGEST + 1), "20 MB"), ("huge.png", drawing((9000, 4)), "8,000")])
def test_what_is_no_usable_picture_is_refused_and_nothing_changes(panel, name, data, said):
    answer = save(panel, files={"picture": (name, data, "image/png")}, brand_name="Acme")
    assert answer.status_code == 422 and said in answer.text and 'value="Acme"' in answer.text
    assert branding.version() is None and settings.brand_name == "Sauron"


# Which part of the picture is used

def halves(kind="PNG", size=(600, 300), **more):
    """Red on the left, blue on the right."""
    image, made = Image.new("RGB", size, "red"), io.BytesIO()
    image.paste("blue", (size[0] // 2, 0, *size))
    image.save(made, kind, **({"quality": 95} if kind == "JPEG" else {}), **more)
    return {"picture": ("a", made.getvalue(), "image/png")}


def shown():
    return Image.open(io.BytesIO(branding.picture())).convert("RGBA")


def solid(image):
    """Where something is drawn, without the faint edge that scaling leaves."""
    return image.getchannel("A").point(lambda a: 255 * (a > 128)).getbbox()


def colors(image):
    return {name for name, color in (("red", (255, 0, 0)), ("blue", (0, 0, 255))) for _, pixel in image.getcolors(maxcolors=2 ** 20)
            if pixel[3] > 200 and max(abs(a - b) for a, b in zip(pixel, color)) < 40}


def test_a_logo_with_a_see_through_background_stays_whole_without_its_margin(panel):
    logo, made = Image.new("RGBA", (800, 400), (0, 0, 0, 0)), io.BytesIO()
    logo.paste("navy", (150, 150, 650, 250))  # 500 x 100
    logo.save(made, "PNG")
    save(panel, files={"picture": ("logo.png", made.getvalue(), "image/png")})
    left, top, right, bottom = solid(shown())
    assert (left, right) == (0, 512) and abs(bottom - top - 102) <= 3 and abs(top - 205) <= 2


def test_the_chosen_part_is_used(panel):
    save(panel, files=halves(), part="0.5,0,0.5")
    assert colors(shown()) == {"blue"} and shown().getextrema()[3] == (255, 255)
    save(panel, files=halves(), part="0,0,0.5")
    assert colors(shown()) == {"red"}
    save(panel, files=halves(), part="0,-0.25,1")
    assert colors(shown()) == {"red", "blue"} and solid(shown()) == (0, 128, 512, 384), "all of it, with room above and below"


def test_another_part_can_be_chosen_later_without_the_file(panel):
    save(panel, files=halves(), part="0,0,0.5")
    first = branding.version()
    save(panel, brand_name="Acme")
    assert branding.version() == first, "saving the name leaves the picture alone"
    page = panel.get(PAGE).text
    assert 'data-part="0.0000,0.0000,0.5000"' in page
    whole = panel.get(re.search(r'data-whole="([^"]+)"', page)[1])
    assert whole.headers["content-type"] == "image/webp" and Image.open(io.BytesIO(whole.content)).size == (600, 300)
    for _ in range(3):
        save(panel, part="0.5,0,0.5")
        assert colors(shown()) == {"blue"} and branding.version() != first
    branding.forget()
    assert 'data-part="0.5000,0.0000,0.5000"' in panel.get(PAGE).text
    assert panel.get(re.search(r'data-whole="([^"]+)"', page)[1]).content == whole.content, "the whole picture stays as it was"


def test_a_picture_from_the_first_version_can_be_cut_too(panel):
    old, made = Image.new("RGBA", (512, 512), (0, 0, 0, 0)), io.BytesIO()
    old.paste("red", (0, 128, 256, 384)), old.paste("blue", (256, 128, 512, 384))
    old.save(made, "PNG")
    branding.PLACE.parent.mkdir(parents=True)
    branding.PLACE.write_bytes(made.getvalue())
    branding.forget()
    page = panel.get(PAGE).text
    assert 'data-part=""' in page and panel.get(re.search(r'data-whole="([^"]+)"', page)[1]).content == made.getvalue()
    save(panel, part="0.5,0.25,0.5")
    assert colors(shown()) == {"blue"} and shown().getextrema()[3] == (255, 255)
    save(panel, part="0,0.25,0.5")
    assert colors(shown()) == {"red"}


@pytest.mark.parametrize("part", ["nan,0,1", "0,inf,1", "a", "1,2", "0,0,0.5,1", "5,5,0.5", "-3,-3,0.00001", "0,0,0", "0,0,99", "9,9,1"])
def test_a_part_outside_of_the_picture_still_shows_some_of_it(panel, part):
    assert save(panel, files=halves(), part=part).status_code == 303
    assert colors(shown()) and solid(shown())[2] - solid(shown())[0] == 512


def test_photos_from_a_camera_are_made_smaller_and_turned_upright(panel):
    turned = Image.Exif()
    turned[0x0112] = 6  # The camera was held upright: left is top.
    assert save(panel, files=halves("JPEG", (12000, 1200), exif=turned), part="0,0,0.1").status_code == 303
    whole = Image.open(io.BytesIO(panel.get(re.search(r'data-whole="([^"]+)"', panel.get(PAGE).text)[1]).content))
    assert whole.size == (205, 2048) and not whole.getexif() and colors(shown()) == {"red"}
    save(panel, part="0,0.88,0.1")
    assert colors(shown()) == {"blue"}


@pytest.mark.parametrize("mode", ["P", "L", "LA", "1", "RGB"])
def test_every_kind_of_png_works(panel, mode):
    image, made = Image.new("L", (300, 300), 0), io.BytesIO()
    image.paste(255, (0, 0, 150, 300))
    image.convert(mode).save(made, "PNG", **({"transparency": (0, 0, 0)} if mode == "RGB" else {}))
    save(panel, files={"picture": ("a.png", made.getvalue(), "image/png")})
    see_through = shown().getpixel((400, 256))[3] == 0 if mode != "RGB" else True
    assert shown().getpixel((100, 256)) == (255, 255, 255, 255) and see_through == (mode == "RGB")
    assert mode != "RGB" or solid(shown())[2] - solid(shown())[0] == 256, "a see-through color stays see-through"


def test_the_eye_leaves_nothing_of_the_picture_behind(panel):
    save(panel, files=halves())
    assert len(list(branding.PLACE.parent.iterdir())) == 2
    save(panel, picture_back="true", part="0,0,0.5")
    assert list(branding.PLACE.parent.iterdir()) == [] and "data-whole" not in panel.get(PAGE).text
    assert panel.get("/admin/api/settings/branding/whole").status_code == 404


def test_a_part_without_a_picture_changes_nothing(panel):
    assert save(panel, part="0,0,0.5").status_code == 303 and branding.version() is None


def test_after_a_mistake_in_the_name_the_picture_has_to_be_chosen_again(panel):
    answer = save(panel, files=halves(), brand_name="<b>")
    assert answer.status_code == 422 and "Choose the picture again" in answer.text and branding.version() is None


def test_nothing_hidden_in_the_file_is_kept(panel):
    from PIL.PngImagePlugin import PngInfo
    told, made = PngInfo(), io.BytesIO()
    told.add_text("Author", "Dana Example")
    Image.new("RGBA", (40, 40), "blue").save(made, "PNG", pnginfo=told)
    save(panel, files={"picture": ("logo.png", made.getvalue(), "image/png")})
    assert all(b"Dana Example" not in file.read_bytes() for file in branding.PLACE.parent.iterdir())


def test_only_administrators_change_it(panel):
    assert panel.post(FORM, data={"brand_name": "x"}, headers={"origin": "https://elsewhere.example"}).status_code == 403
    save(panel, files=halves())
    panel.cookies.clear()
    assert panel.get("/admin/api/settings/branding/whole").status_code == 401, "only its square is for everybody"
    assert save(panel, brand_name="x").status_code == 401 and settings.brand_name == "Sauron"


def test_variables_set_the_name_and_the_control_panel_wins(panel, tmp_path, monkeypatch):
    from src.config import _load_persisted_settings
    monkeypatch.setenv("BRAND_NAME", "From outside")
    monkeypatch.setenv("BRAND_LINE", "")
    assert (Settings().brand_name, Settings().brand_line) == ("From outside", "")
    save(panel, brand_name="From the panel")
    assert settings.brand_name == "From the panel"
    (tmp_path / "data").mkdir()
    catalog.SETTINGS_PATH.rename(tmp_path / "data/settings.json")
    monkeypatch.chdir(tmp_path)
    assert _load_persisted_settings(Settings()).brand_name == "From the panel", "after a restart too"


def test_an_empty_variable_means_sauron(monkeypatch):
    monkeypatch.setenv("BRAND_NAME", "")
    assert Settings().brand_name == "Sauron"


# The pages for everybody else

@pytest.mark.parametrize("file", ["documents_page/static/page.html", "documents_page/static/message.html", "widgets/static/page.html", "widgets/static/message.html"])
def test_pages_for_others_have_the_same_name_and_picture(named, file):
    page = (SRC / file).read_text()
    assert "eye.svg" in branding.dressed(page)
    branding.keep(branding.opened(drawing()))
    page = branding.dressed(page)
    assert "eye." not in page and "Sauron" not in page and "image/svg+xml" not in page
    assert page.count(f"static/brand.png?v={branding.version()}\"") >= 2


@pytest.fixture
def outside(monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "http://testserver")
    monkeypatch.setattr(settings, "figure_link_signing_secret", "s" * 40)
    monkeypatch.setattr(settings, "widgets_address", "http://testserver")


@pytest.mark.parametrize("place", ["/my-documents", "/widgets"])
def test_their_picture_needs_no_sign_in(panel, outside, place):
    panel.cookies.clear()
    assert panel.get(f"{place}/static/brand.png").status_code == 404
    branding.keep(branding.opened(drawing()))
    answer = panel.get(f"{place}/static/brand.png?v={branding.version()}")
    assert answer.status_code == 200 and answer.content == branding.picture()
    if place == "/widgets":
        assert "immutable" in answer.headers["cache-control"] and panel.get(f"{place}/static/brand.png?v=another").headers["cache-control"] == "no-cache"
    assert (answer.headers.get("access-control-allow-origin") == "*") == (place == "/widgets"), "websites show it on their button"


def test_the_preview_of_a_widget_shows_it(panel):
    branding.keep(branding.opened(drawing()))
    (address,) = set(re.findall(r'src="([^"]*brand\.png[^"]*)"', panel.get("/admin/widgets/preview").text))
    answer = panel.get(address)
    assert answer.content == branding.picture() and "immutable" in answer.headers["cache-control"]


def test_someone_without_a_session_reads_the_name_too(panel, outside, named):
    panel.cookies.clear()
    page = panel.get("/my-documents/").text
    assert "Acme & Sons' Library" in unescape(page) and "Sauron" not in page


def test_open_webui_gets_the_name_of_the_model(monkeypatch):
    import asyncio
    from src.api.routes_openai_compat import list_models
    (model,) = asyncio.run(list_models())["data"]
    assert model["id"] == "sauron" and "name" not in model
    monkeypatch.setattr(settings, "brand_name", "Acme Library")
    (model,) = asyncio.run(list_models())["data"]
    assert (model["id"], model["name"]) == ("sauron", "Acme Library"), "the id stays, so nothing has to be connected again"


# The name in the texts of the program itself

def test_messages_use_it(named):
    from src.agent.search_record import FELL_BACK
    from src.audit import statistics
    from src.ingestion.reading import explain
    assert explain("memory limit", "a.pdf")["why"] == "This file needs more memory than Acme & Sons' Library may use for one file."
    assert explain("appears to be a binary file", "Sauron notes.exe")["why"] == "Acme & Sons' Library can't read .exe files."
    assert statistics.about("internal")[0] == "An error in Acme & Sons' Library" and statistics.about("unheard of") is None
    assert "Sauron" not in branding.branded(FELL_BACK)


def test_every_fixed_message_is_used_with_the_name():
    """A text in a constant is made once, when the program starts. So whoever shows it has to put in the name of now."""
    import ast
    allowed = {"PROBE", "REASONS", "RESULTS", "_MISSING", "_FAILURES", "SAID"}  # the first is for no one to read, the others are checked above
    for file in SRC.rglob("*.py"):
        code = file.read_text()
        if "Sauron" not in code or file.name in ("config.py", "branding.py", "emergency.py"):
            continue
        for node in ast.parse(code).body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and re.search(branding.WORD, " ".join(
                    n.value for n in ast.walk(node.value) if isinstance(n, ast.Constant) and isinstance(n.value, str))):
                name = node.targets[0].id
                used = [line.strip() for other in SRC.rglob("*.py") for line in other.read_text().splitlines() if re.search(rf"\b{name}\b(?!\s*=)", line) and "import" not in line]
                assert name in allowed or any("branded(" in line for line in used), (file.name, name, used)


def test_only_the_word_itself_is_the_name(named):
    told = "Sauron reads it. Sauron's queue. SauronMarkdown, X-Sauron-Groups, sauron.example.org, Sauron_Overview.pptx"
    assert branding.branded(told) == ("Acme & Sons' Library reads it. Acme & Sons' Library's queue. "
                                   "SauronMarkdown, X-Sauron-Groups, sauron.example.org, Sauron_Overview.pptx")
    assert f"{branding.brand}" == "Acme & Sons' Library"


def test_documents_that_mention_sauron_are_left_alone(panel, named):
    panel.add(query_text="Who is Sauron in the book?")
    assert "Who is Sauron in the book?" in panel.get("/admin/questions").text


@pytest.mark.parametrize("file", sorted(p for p in SRC.rglob("*.js") if "vendor" not in p.parts), ids=lambda p: p.name)
def test_scripts_take_the_name_from_the_page(file):
    code = re.sub(r"/\*.*?\*/|(?<![:\"'])//[^\n]*", "", file.read_text(), flags=re.S)
    left = [line.strip()[:120] for line in code.splitlines() if re.search(r"(?<![\w-])Sauron(?![\w-])", line) and "|| 'Sauron'" not in line and '|| "Sauron"' not in line]
    assert [line for line in left if "Sauron chat:" not in line] == []  # that is for the developers of the other website
