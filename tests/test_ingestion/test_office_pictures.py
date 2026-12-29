"""Every picture a Word, PowerPoint or Excel file shows is read, or a note says it is missing."""
import io
import shutil
import zipfile
from unittest.mock import patch

import pytest
from PIL import Image

from src.config import settings
from src.figures.storage import extraction_assets
from src.ingestion import figure_extract
from src.ingestion.parser import parse_document
from tests.test_ingestion.test_emf import sample_emf

R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NAMES = (f'xmlns:r="{R}" xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
         'xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" '
         'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
         'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
         'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
needs_inkscape = pytest.mark.skipif(not shutil.which("inkscape"), reason="native EMF renderer required")


def picture(width, height=300):
    """A picture that the tests recognize by its width."""
    stream = io.BytesIO()
    Image.new("RGB", (width, height), (width % 255, 80, 160)).save(stream, "PNG")
    stream.seek(0)
    return stream


def widths(regions):
    return [region.width for region in regions]


def read(path):
    """The pictures of a file and the notes shown to the user."""
    with extraction_assets(path.parent / "figures") as notes:
        return figure_extract.extract_image_regions_for_path(path), notes


# --- Word -----------------------------------------------------------------------

@pytest.fixture
def word(tmp_path):
    from docx import Document
    document = Document()
    document.add_heading("Pumps", level=1)
    document.add_paragraph("Two pumps feed the tank.")

    def save():
        path = tmp_path / "pumps.docx"
        document.save(str(path))
        return path
    document.save_file = save
    return document


def word_xml(xml):
    from docx.oxml import parse_xml
    return parse_xml(xml.replace(">", f" {NAMES}>", 1))


def add_part(part, name, raw, kind="image", content_type="application/octet-stream"):
    """Put a file into an Office file as it is, and return the ID of the link to it."""
    if type(part).__module__.startswith("docx"):
        from docx.opc.packuri import PackURI
        from docx.opc.part import Part
        return part.relate_to(Part(PackURI(name), content_type, raw, part.package), f"{R}/{kind}")
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI
    return part.relate_to(Part(PackURI(name), content_type, part.package, raw), f"{R}/{kind}")


OLD_FORMAT = '<w:p><w:r><w:{tag}><v:shape id="s" alt="{alt}"><v:imagedata r:id="{link}" o:title="plan"/></v:shape></w:{tag}></w:r></w:p>'


def test_a_picture_only_in_the_page_header_is_read(word):
    word.sections[0].header.paragraphs[0].add_run().add_picture(picture(401))

    regions, notes = read(word.save_file())

    assert widths(regions) == [401]
    assert regions[0].section_path == ["Page header"]
    assert notes == []


def test_pictures_of_header_and_footer_follow_those_of_the_text(word):
    word.add_picture(picture(402))
    word.sections[0].header.paragraphs[0].add_run().add_picture(picture(401))
    word.sections[0].footer.paragraphs[0].add_run().add_picture(picture(403))

    regions, _ = read(word.save_file())

    assert widths(regions)[0] == 402
    assert sorted(widths(regions)) == [401, 402, 403]
    assert [r.figure_id for r in regions] == ["fig-001", "fig-002", "fig-003"]
    assert [r.index for r in regions] == [0, 1, 2]


def test_a_picture_shown_again_in_header_or_footer_is_read_once(word):
    word.add_picture(picture(402))
    section = word.sections[0]
    for number in (402, 401):
        section.header.paragraphs[0].add_run().add_picture(picture(number))
        section.footer.paragraphs[0].add_run().add_picture(picture(number))

    assert widths(read(word.save_file())[0]) == [402, 401]


@pytest.mark.parametrize("tag", ["pict", "object"])
def test_a_picture_in_the_older_word_format_keeps_its_place(word, tag):
    link, _ = word.part.get_or_add_image(picture(404))
    word.element.body.insert(2, word_xml(OLD_FORMAT.format(tag=tag, link=link, alt="Site plan")))
    word.element.body.insert(3, word_xml("<w:p><w:r><w:t>The tank holds two days of water.</w:t></w:r></w:p>"))

    regions, _ = read(word.save_file())

    assert widths(regions) == [404]
    region = regions[0]
    assert (region.alt_text, region.section_path) == ("Site plan", ["Pumps"])
    assert region.previous_text == "Two pumps feed the tank."
    assert region.following_text == "The tank holds two days of water."


@pytest.mark.parametrize("tag", ["pict", "object"])
def test_an_older_picture_in_a_text_box_keeps_its_own_alternative_text(word, tag):
    link, _ = word.part.get_or_add_image(picture(404))
    inner = OLD_FORMAT.format(tag=tag, link=link, alt="Site plan")
    frame = '<w:p xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><w:r><w:drawing>'
    word.element.body.insert(2, word_xml(
        f'{frame}<wp:docPr id="1" name="Box" descr="A box"/><w:txbxContent>{inner}</w:txbxContent></w:drawing></w:r></w:p>'))

    assert [r.alt_text for r in read(word.save_file())[0]] == ["Site plan"]


BOTH_WAYS = ('<w:p><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>{new}</w:drawing></mc:Choice>'
             '<mc:Fallback><w:pict><v:shape id="s"><v:imagedata r:id="{link}"/></v:shape></w:pict></mc:Fallback>'
             '</mc:AlternateContent></w:r></w:p>')


@pytest.mark.parametrize("new", ['<a:blip r:embed="{link}"/>', ""])
def test_a_picture_stored_for_new_and_old_word_is_read_once(word, new):
    link, _ = word.part.get_or_add_image(picture(405))
    word.element.body.insert(2, word_xml(BOTH_WAYS.replace("{new}", new).format(link=link)))

    assert widths(read(word.save_file())[0]) == [405]


def test_a_picture_no_longer_shown_is_left_out(word):
    word.part.get_or_add_image(picture(406))
    word.add_picture(picture(402))

    assert widths(read(word.save_file())[0]) == [402]


@pytest.mark.parametrize("followed", [True, False])
def test_the_svg_beside_a_picture_is_not_reported_as_missing(word, followed):
    word.add_picture(picture(402))
    link = add_part(word.part, "/word/media/image9.svg", b"<svg/>", content_type="image/svg+xml")
    blip = next(word.element.body.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}blip"))
    blip.append(word_xml(f'<a:extLst><a:ext uri="svg"><a:svgBlip r:embed="{link}"/></a:ext></a:extLst>'))
    path = word.save_file()

    with patch.object(figure_extract, "_linked_pictures", wraps=figure_extract._linked_pictures if followed else None,
                      side_effect=None if followed else KeyError("rId7")):
        regions, notes = read(path)

    assert widths(regions) == [402] and notes == []


def test_pictures_in_footnotes_and_diagrams_are_read(word):
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    for number, (kind, name) in enumerate((("footnotes", "/word/footnotes.xml"), ("diagramDrawing", "/word/diagrams/drawing1.xml"))):
        part = Part(PackURI(name), "application/xml", b'<x embed="rId1"/>', word.part.package)
        assert part.relate_to(word.part.package.get_or_add_image_part(picture(410 + number)), RT.IMAGE) == "rId1"
        word.part.relate_to(part, f"{R}/{kind}")

    assert sorted(widths(read(word.save_file())[0])) == [410, 411]


@needs_inkscape
def test_a_drawing_pasted_as_emf_is_turned_into_a_picture(word):
    link = add_part(word.part, "/word/media/image9.emf", sample_emf(), content_type="image/x-emf")
    word.element.body.insert(2, word_xml(OLD_FORMAT.format(tag="object", link=link, alt="")))

    regions, notes = read(word.save_file())

    assert len(regions) == 1 and notes == []
    assert regions[0].image_bytes.startswith(b"\x89PNG")
    assert max(regions[0].width, regions[0].height) == settings.emf_render_max_edge
    assert regions[0].previous_text == "Two pumps feed the tank."


def test_a_small_emf_icon_is_skipped_without_turning_it_into_a_picture(word):
    import struct
    icon = bytearray(sample_emf())
    struct.pack_into("<4i", icon, 24, 0, 0, 1000, 1000)  # one centimeter wide and high
    link = add_part(word.part, "/word/media/image9.emf", bytes(icon))
    word.element.body.insert(2, word_xml(OLD_FORMAT.format(tag="object", link=link, alt="")))

    with patch("src.ingestion.emf.EmfConverter.convert") as convert:
        assert read(word.save_file()) == ([], [])
    convert.assert_not_called()


def test_pictures_that_cannot_be_read_are_named_in_a_note(word, monkeypatch):
    monkeypatch.setattr(settings, "figure_max_pixels", 200_000)
    word.add_picture(picture(402))
    word.add_picture(picture(1000))
    for number, raw in enumerate((b"\xd7\xcd\xc6\x9a" + bytes(60), b"\xd7\xcd\xc6\x9a" + bytes(61))):
        link = add_part(word.part, f"/word/media/image{number + 8}.wmf", raw)
        for _ in range(2):  # shown twice, but one picture
            word.element.body.insert(2, word_xml(OLD_FORMAT.format(tag="object", link=link, alt="")))

    regions, notes = read(word.save_file())

    assert widths(regions) == [402]
    assert notes == ["3 pictures could not be read and are missing: 2 in WMF format, 1 with more than 0.2 megapixels."]


def test_a_picture_that_is_only_linked_is_named_in_a_note(word):
    link = word.part.relate_to("file:///plans/site.png", f"{R}/image", is_external=True)
    word.element.body.insert(2, word_xml(OLD_FORMAT.format(tag="pict", link=link, alt="")))

    assert read(word.save_file()) == ([], ["1 picture is only linked, not stored in the file, and is missing."])


def described(path, base=""):
    from src.ingestion.pdf_extract import ProseBlock

    def describe(region):
        return [], [ProseBlock(text=f"A drawing {region.width} wide.", page=region.page)]
    with patch.object(figure_extract, "run_strategy", side_effect=describe), \
            patch.object(figure_extract, "ocr_image", return_value=""):
        return figure_extract.enrich_office_document_with_figures(path, base)


def test_descriptions_of_pictures_without_a_place_are_added_at_the_end(word):
    from src.ingestion.page_numbers import document_passages
    from src.ingestion.prepared import PreparedDocument
    word.add_picture(picture(402))
    word.add_paragraph("The tank holds two days of water.")
    word.sections[0].header.paragraphs[0].add_run().add_picture(picture(401))
    path = word.save_file()

    office = described(path)

    text = office.enriched_text
    assert text.index("402 wide") < text.index("two days of water") < text.index("401 wide")
    assert text.count("401 wide") == text.count("402 wide") == 1
    passages = document_passages(PreparedDocument(parse_document(path), office=office), text, 1024, 100)
    assert sum("401 wide" in passage.text for passage in passages) == 1


def test_a_file_whose_layout_cannot_be_followed_still_gives_its_pictures(word):
    word.add_picture(picture(402))
    path = word.save_file()

    with patch.object(figure_extract, "_linked_pictures", side_effect=KeyError("rId7")):
        regions, _ = read(path)

    assert widths(regions) == [402]
    placed = {block.figure.figure_id for block in parse_document(path).blocks if block.figure}
    assert not placed & {region.figure_id for region in regions}  # else its text would land at another picture's place


# --- PowerPoint -----------------------------------------------------------------

@pytest.fixture
def slides(tmp_path):
    from pptx import Presentation
    presentation = Presentation()

    def add(title, layout=5):
        slide = presentation.slides.add_slide(presentation.slide_layouts[layout])
        slide.shapes.title.text = title
        return slide

    def save():
        path = tmp_path / "pumps.pptx"
        presentation.save(str(path))
        return path
    presentation.add, presentation.save_file = add, save
    return presentation


def slide_xml(xml):
    from pptx.oxml import parse_xml
    return parse_xml(xml.replace(">", f" {NAMES}>", 1))


def fill(link):
    return slide_xml(f'<a:blipFill><a:blip r:embed="{link}"/><a:stretch><a:fillRect/></a:stretch></a:blipFill>')


def set_background(slide, image):
    background = slide_xml("<p:bg><p:bgPr><a:effectLst/></p:bgPr></p:bg>")
    background[0].insert(0, fill(slide.part.get_or_add_image_part(image)[1]))
    slide._element.cSld.insert(0, background)


def test_a_picture_in_a_picture_placeholder_is_read(slides):
    slide = slides.add("Pumps", layout=8)
    slide.placeholders[1].insert_picture(picture(501))
    slide.placeholders[2].text = "Two pumps feed the tank."

    regions, notes = read(slides.save_file())

    assert widths(regions) == [501] and notes == []
    assert (regions[0].figure_id, regions[0].page, regions[0].section_path) == ("s1-fig-001", 0, ["Pumps"])
    assert regions[0].following_text == "Two pumps feed the tank."


def test_a_shape_filled_with_a_picture_gives_its_picture_and_its_text(slides):
    slide = slides.add("Pumps")
    shape = slide.shapes.add_shape(1, 0, 2_000_000, 3_000_000, 2_000_000)
    shape.text = "Pump room"
    shape._element.spPr.insert(2, fill(slide.part.get_or_add_image_part(picture(502))[1]))
    path = slides.save_file()

    assert widths(read(path)[0]) == [502]
    assert "Pump room" in parse_document(path).text


def test_the_background_of_a_slide_belongs_to_that_slide(slides):
    slides.add("Tank").shapes.add_picture(picture(503), 0, 2_000_000)
    slide = slides.add("Pumps")
    slide.shapes.add_picture(picture(504), 0, 2_000_000)
    set_background(slide, picture(505))

    regions, _ = read(slides.save_file())

    assert [(r.width, r.page, r.figure_id) for r in regions] == [
        (503, 0, "s1-fig-001"), (504, 1, "s2-fig-001"), (505, 1, "s2-fig-002")]
    assert regions[2].section_path == ["Pumps"]


def test_the_preview_of_an_embedded_object_is_read_in_its_place(slides):
    slide = slides.add("Pumps")
    link = slide.part.get_or_add_image_part(picture(506))[1]
    slide.shapes._spTree.append(slide_xml(
        '<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="9" name="Object" descr="Pump plan"/><p:cNvGraphicFramePr/><p:nvPr/>'
        '</p:nvGraphicFramePr><p:xfrm><a:off x="0" y="0"/><a:ext cx="9" cy="9"/></p:xfrm><a:graphic>'
        '<a:graphicData uri="http://schemas.openxmlformats.org/presentationml/2006/ole"><mc:AlternateContent>'
        '<mc:Choice Requires="v"><p:oleObj spid="_x0000_s1026" name="Visio"/></mc:Choice><mc:Fallback><p:oleObj name="Visio"><p:pic>'
        f'<p:blipFill><a:blip r:embed="{link}"/></p:blipFill></p:pic></p:oleObj></mc:Fallback>'
        '</mc:AlternateContent></a:graphicData></a:graphic></p:graphicFrame>'))

    regions, _ = read(slides.save_file())

    assert [(r.width, r.alt_text, r.figure_id) for r in regions] == [(506, "Pump plan", "s1-fig-001")]


def test_pictures_of_the_template_are_not_contents_of_the_slides(slides):
    slide = slides.add("Pumps")
    layout = slide.slide_layout
    layout.shapes._spTree.append(slide_xml(
        f'<p:pic><p:blipFill><a:blip r:embed="{layout.part.get_or_add_image_part(picture(507))[1]}"/></p:blipFill></p:pic>'))

    assert read(slides.save_file()) == ([], [])


def test_a_link_to_another_slide_does_not_bring_its_pictures(slides):
    first, second = slides.add("Start"), slides.add("Pumps")
    set_background(second, picture(508))
    first.part.relate_to(second.part, f"{R}/slide")

    assert [(r.width, r.page) for r in read(slides.save_file())[0]] == [(508, 1)]


# --- Excel ----------------------------------------------------------------------

def workbook_with(path, name, raw):
    from openpyxl import Workbook
    Workbook().save(path)
    with zipfile.ZipFile(path, "a") as package:
        package.writestr(f"xl/media/{name}", raw)
    return path


@needs_inkscape
def test_a_drawing_pasted_as_emf_into_a_workbook_is_read(tmp_path):
    regions, notes = read(workbook_with(tmp_path / "pumps.xlsx", "image1.emf", sample_emf()))
    assert len(regions) == 1 and notes == []


def test_a_picture_of_a_workbook_that_cannot_be_read_is_named_in_a_note(tmp_path):
    regions, notes = read(workbook_with(tmp_path / "pumps.xlsx", "image1.png", b"not a picture"))
    assert regions == []
    assert notes == ["1 picture could not be read and is missing: 1 damaged or in an unknown format."]
