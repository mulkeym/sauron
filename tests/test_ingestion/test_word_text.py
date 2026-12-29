"""All text a Word file shows is read, once, in its order and in the right column."""
import pytest
from docx import Document

from src.figures.storage import extraction_assets
from src.ingestion.parser import parse_document
from tests.test_ingestion.test_office_pictures import picture, slide_xml, word_xml

R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MATH = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
SHAPE = 'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
SMART = 'xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram"'
CHART = 'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"'


def run(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def para(inner):
    return f"<w:p>{inner}</w:p>"


def control(inner, settings=""):
    return f"<w:sdt><w:sdtPr>{settings}</w:sdtPr><w:sdtContent>{inner}</w:sdtContent></w:sdt>"


def cell(inner, settings=""):
    return f"<w:tc><w:tcPr>{settings}</w:tcPr>{inner}</w:tc>"


def row(*cells):
    return f"<w:tr>{''.join(cells)}</w:tr>"


def table(*rows):
    return f"<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>{''.join(rows)}</w:tbl>"


def box(inner):
    return f"<w:r><w:drawing><wps:wsp {SHAPE}><wps:txbx><w:txbxContent>{inner}</w:txbxContent></wps:txbx></wps:wsp></w:drawing></w:r>"


def older_box(inner):
    return f"<w:r><w:pict><v:shape><v:textbox><w:txbxContent>{inner}</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"


def document(*xml):
    made = Document()
    for number, part in enumerate(xml):
        made.element.body.insert(number, word_xml(part))
    return made


def parsed(made, tmp_path):
    path = tmp_path / "pumps.docx"
    made.save(str(path))
    return parse_document(path)


def text_of(tmp_path, *xml):
    return parsed(document(*xml), tmp_path).text


def add_part(made, name, xml, kind):
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    raw = xml if isinstance(xml, bytes) else xml.encode()
    return made.part.relate_to(Part(PackURI(name), "application/xml", raw, made.part.package), f"{R}/{kind}")


MARK = run("Tank 7")
BOTH_WAYS = (f'<w:r><mc:AlternateContent><mc:Choice Requires="wps">{box(para(MARK))[5:-6]}</mc:Choice>'
             f'<mc:Fallback>{older_box(para(MARK))[5:-6]}</mc:Fallback></mc:AlternateContent></w:r>')


@pytest.mark.parametrize("xml", [
    pytest.param(xml, id=name) for name, xml in {
        "paragraph": para(MARK),
        "control": control(para(MARK)),
        "control in a control": control(control(para(MARK))),
        "control in a line": para(run("See ") + control(MARK) + run(".")),
        "control around a table": control(table(row(cell(para(MARK))))),
        "control around a row": table(control(row(cell(para(MARK))))),
        "control around a cell": table(row(control(cell(para(MARK))))),
        "control in a cell": table(row(cell(control(para(MARK))))),
        "control in the line of a cell": table(row(cell(para(control(MARK))))),
        "table in a cell": table(row(cell(para(run("Tanks")) + table(row(cell(para(MARK)))) + para("")))),
        "text box": para(box(para(MARK))),
        "older text box": para(older_box(para(MARK))),
        "text box for new and old Word": para(BOTH_WAYS),
        "text box in a cell": table(row(cell(para(box(para(MARK)))))),
        "table in a text box": para(box(table(row(cell(para(MARK)))) + para(""))),
        "inserted": para(f"<w:ins>{MARK}</w:ins>"),
        "moved here": para(f"<w:moveTo>{MARK}</w:moveTo>"),
        "inserted in a cell": table(row(cell(para(f"<w:ins>{MARK}</w:ins>")))),
        "link": para(f'<w:hyperlink w:anchor="x">{MARK}</w:hyperlink>'),
        "link in a control": para(control(f'<w:hyperlink w:anchor="x">{MARK}</w:hyperlink>')),
        "field": para(f'<w:fldSimple w:instr="REF x">{MARK}</w:fldSimple>'),
        "smart tag": para(f'<w:smartTag w:element="x">{MARK}</w:smartTag>'),
        "custom XML": f'<w:customXml w:element="x">{para(MARK)}</w:customXml>',
        "formula": para(f"<m:oMath {MATH}><m:r><m:t>Tank 7</m:t></m:r></m:oMath>"),
    }.items()])
def test_text_in_every_place_is_read_once(tmp_path, xml):
    assert text_of(tmp_path, xml).count("Tank 7") == 1


@pytest.mark.parametrize("xml", [
    pytest.param(xml, id=name) for name, xml in {
        "deleted": para('<w:del><w:r><w:delText>Tank 7</w:delText></w:r></w:del>'),
        "moved away": para(f"<w:moveFrom>{MARK}</w:moveFrom>"),
        "field code": para("<w:r><w:instrText>Tank 7</w:instrText></w:r>"),
        "prompt of an empty control": para(run("Tank: ") + control(MARK, "<w:showingPlcHdr/>")),
        "prompt of an empty block": control(para(MARK), "<w:showingPlcHdr/>"),
    }.items()])
def test_text_that_is_not_part_of_the_document_is_left_out(tmp_path, xml):
    assert "Tank 7" not in text_of(tmp_path, xml)


def test_controls_and_boxes_stand_where_the_document_has_them(tmp_path):
    text = text_of(
        tmp_path, para(run("One ") + control(run("two")) + run(" three.")), control(para(run("Four."))),
        para(run("Five.") + box(para(run("Six.")) + para(run("Seven."))) + run(" And a half.")), para(run("Eight.")))

    assert text == "One two three.\n\nFour.\n\nFive. And a half.\n\nSix.\n\nSeven.\n\nEight."


def test_a_heading_in_a_control_opens_a_section_and_one_in_a_box_does_not(tmp_path):
    heading = '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
    blocks = parsed(document(
        control(para(heading + run("Pumps"))), para(run("Two pumps.") + box(para(heading + run("Note")))), para(run("One tank."))),
        tmp_path).blocks

    assert [(b.block_type, b.text, b.section_path) for b in blocks] == [
        ("heading", "Pumps", ["Pumps"]), ("paragraph", "Two pumps.", ["Pumps"]),
        ("paragraph", "Note", ["Pumps"]), ("paragraph", "One tank.", ["Pumps"])]


def test_a_picture_in_a_text_box_keeps_its_neighbours(tmp_path):
    from src.ingestion.figure_extract import extract_image_regions_docx
    made = document(para(run("Two pumps.") + box(para(run("Site plan")) + para("<w:r/>"))), para(run("One tank.")))
    made.add_picture(picture(402))
    drawing = next(made.element.body.iter("{*}inline")).getparent()
    list(made.element.body.iter("{*}txbxContent"))[0][1][0].append(drawing)

    placed = [b.figure for b in parsed(made, tmp_path).blocks if b.figure]

    assert [(f.previous_text, f.following_text) for f in placed] == [("Site plan", "One tank.")]
    assert len(extract_image_regions_docx(tmp_path / "pumps.docx")) == 1


def test_line_breaks_tabs_and_indentation_stay_as_they_are(tmp_path):
    line = "<w:r><w:t xml:space='preserve'>  mtu</w:t><w:tab/><w:t>1500</w:t><w:br/><w:t>non</w:t><w:noBreakHyphen/><w:t>stop</w:t><w:br w:type='page'/></w:r>"
    made = document(para('<w:pPr><w:tabs><w:tab w:val="left" w:pos="9"/></w:tabs></w:pPr>' + line))
    from docx.text.paragraph import Paragraph
    from src.ingestion.office_xml import OfficePart
    paragraph = made.element.body[0]

    assert OfficePart(made.part).line(paragraph) == Paragraph(paragraph, made).text == "  mtu\t1500\nnon-stop"


def test_the_indentation_of_configuration_lines_stays(tmp_path):
    from docx.enum.style import WD_STYLE_TYPE
    made = document(para(run("interface wan1")), para(run("  mtu 1500")))
    made.styles.add_style("Code", WD_STYLE_TYPE.PARAGRAPH)
    for paragraph in made.paragraphs:
        paragraph.style = "Code"

    assert [block.text for block in parsed(made, tmp_path).blocks] == ["interface wan1", "  mtu 1500"]


def test_the_older_version_is_read_if_the_newer_one_has_no_text(tmp_path):
    newer = '<mc:Choice Requires="wpc"><w:drawing/></mc:Choice>'
    assert text_of(tmp_path, para(
        f"<w:r><mc:AlternateContent>{newer}<mc:Fallback>{older_box(para(MARK))[5:-6]}</mc:Fallback></mc:AlternateContent></w:r>")) == "Tank 7"


@pytest.mark.parametrize("font, code, shown", [
    ("Symbol", "F0A3", "≤"), ("Symbol", "F06D", "μ"), ("Symbol", "F057", "Ω"), ("Wingdings", "F0FC", "✔"),
    ("Wingdings", "F0FE", "☑"), ("Wingdings", "F0FD", "☒"), ("Wingdings 2", "0052", "☑"), ("Wingdings", "F0E0", "→"), ("Arial", "2265", "≥"), ("Webdings", "F061", "�")])
def test_inserted_symbols_are_read(tmp_path, font, code, shown):
    assert text_of(tmp_path, para(run("Delay ") + f'<w:r><w:sym w:font="{font}" w:char="{code}"/></w:r>' + run(" 5 ms"))) == f"Delay {shown} 5 ms"


def test_a_formula_keeps_its_meaning(tmp_path):
    def part(name, text):
        return f"<m:{name}><m:r><m:t>{text}</m:t></m:r></m:{name}>"
    fraction = f"<m:f>{part('num', 'size + 8')}{part('den', 'rate')}</m:f>"
    power = f"<m:sSup>{part('e', '2')}{part('sup', 'n')}</m:sSup>"
    root = f"<m:rad>{part('deg', '')}{part('e', 'x')}</m:rad>"
    low = f"<m:sSub>{part('e', 't')}{part('sub', '0')}</m:sSub>"
    bracket = f"<m:d>{part('e', 'y')}</m:d>"
    total = f'<m:nary><m:naryPr><m:chr m:val="∑"/></m:naryPr>{part("sub", "i")}{part("sup", "9")}{part("e", "z")}</m:nary>'

    assert text_of(tmp_path, para(f"<m:oMath {MATH}><m:r><m:t>t=</m:t></m:r>{fraction}{power}{root}{low}{bracket}{total}</m:oMath>")) \
        == "t=(size + 8)/(rate)2^(n)√(x)t_(0)(y)∑_(i)^(9)z"


@pytest.mark.parametrize("field, shown", [
    ('<w:checkBox><w:default w:val="0"/><w:checked/></w:checkBox>', "☒"), ('<w:checkBox><w:default w:val="1"/><w:checked w:val="0"/></w:checkBox>', "☐"),
    ('<w:checkBox><w:default w:val="1"/></w:checkBox>', "☒"), ('<w:ddList><w:result w:val="1"/><w:listEntry w:val="day"/><w:listEntry w:val="night"/></w:ddList>', "night")])
def test_the_fields_of_older_forms_are_read(tmp_path, field, shown):
    assert text_of(tmp_path, para(run("At night: ") + f'<w:r><w:fldChar w:fldCharType="begin"><w:ffData>{field}</w:ffData></w:fldChar></w:r>')) == f"At night: {shown}"


# --- tables ---------------------------------------------------------------------

def grid(rows):
    return table(*(row(*(cell(para(run(value) if value else "")) for value in values)) for values in rows))


def test_equal_and_empty_cells_keep_their_columns(tmp_path):
    assert text_of(tmp_path, grid([["VLAN", "Primary", "Backup", "In use"], ["10", "", "10.0.0.2", "yes"],
                                   ["20", "yes", "yes", "no"], ["", "", "", ""], ["30", "show ip |", "", ""]])) == (
        "VLAN | Primary | Backup | In use\n10 |  | 10.0.0.2 | yes\n20 | yes | yes | no\n30 | show ip |")


def test_columns_that_only_make_space_are_left_out(tmp_path):
    assert text_of(tmp_path, grid([["", "Once upon a time", ""], ["", "there was a pump.", ""]])) == (
        "Once upon a time\nthere was a pump.")


def test_merged_cells_count_for_each_column_and_row_they_cover(tmp_path):
    down, on = '<w:vMerge w:val="restart"/>', "<w:vMerge/>"

    def across(count, more=""):
        return f'<w:gridSpan w:val="{count}"/>{more}'
    text = text_of(tmp_path, table(
        row(cell(para(run("Ports of site A")), across(4))),
        row(cell(para(run("Site"))), cell(para(run("Interfaces")), across(2)), cell(para(run("Speed")))),
        row(cell(para(run("A")), down), cell(para(run("wan1"))), cell(para(run("lan1"))), cell(para(run("1 G")))),
        row(cell(para(""), on), cell(para(run("not used")), across(2)), cell(para(run("10 G")))),
        row(cell(para(run("B"))), cell(para(run("wan2"))), cell(para(run("lan2"))), cell(para(run("1 G"))))))

    assert text == ("Ports of site A\nSite | Interfaces | Interfaces | Speed\nA | wan1 | lan1 | 1 G\n"
                    "A | not used | not used | 10 G\nB | wan2 | lan2 | 1 G")


def test_a_merged_cell_ends_where_another_begins(tmp_path):
    rows = [("A", '<w:vMerge w:val="restart"/>'), ("B", ""), ("", "<w:vMerge/>")]
    assert text_of(tmp_path, table(*(row(cell(para(run(name)), merge), cell(para(run("1 G")))) for name, merge in rows))) \
        == "A | 1 G\nB | 1 G\n | 1 G"


def test_a_long_merged_text_is_there_once(tmp_path):
    long = "Restart both pumps after the tank has been filled, then check the pressure. " * 2
    text = text_of(tmp_path, table(
        row(cell(para(run("Task"))), cell(para(run("Day"))), cell(para(run("Night"))), cell(para(run("Who")))),
        row(cell(para(run("Fill"))), cell(para(run(long)), '<w:gridSpan w:val="2"/>'), cell(para(run("Team B"))))))

    assert text == f"Task | Day | Night | Who\nFill | {long.strip()} |  | Team B"


def test_an_empty_control_around_a_cell_keeps_the_column(tmp_path):
    prompt = control(cell(para(run("Enter the delay"))), "<w:showingPlcHdr/>")
    assert text_of(tmp_path, table(row(cell(para(run("Site"))), cell(para(run("Delay"))), cell(para(run("Speed")))),
                                   row(cell(para(run("A"))), prompt, cell(para(run("1 G")))))) == "Site | Delay | Speed\nA |  | 1 G"


def test_a_row_that_starts_further_right_keeps_its_columns(tmp_path):
    late = f'<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr>{cell(para(run("5 ms")))}</w:tr>'
    assert text_of(tmp_path, table(row(cell(para(run("Site"))), cell(para(run("Delay")))), late)) == "Site | Delay\n | 5 ms"


# --- notes, headers, diagrams, charts --------------------------------------------

def with_notes(made, kind, notes):
    one = kind[:-1]
    names = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    add_part(made, f"/word/{kind}.xml", f"<w:{kind} {names}>" + "".join(
        f'<w:{one} w:id="{number}">{para(run(text))}</w:{one}>' for number, text in notes.items()) + f"</w:{kind}>", kind)
    return made


@pytest.mark.parametrize("kind, label", [("footnotes", "Footnote"), ("endnotes", "Endnote")])
def test_notes_follow_the_text_they_belong_to(tmp_path, kind, label):
    mark = f'<w:r><w:{kind[:-1]}Reference w:id="2"/></w:r>'
    made = with_notes(document(para(run("Two pumps") + mark + run(" run.")), para(run("One tank."))), kind,
                      {"0": "separator", "2": "Only one at night.", "3": "Not shown."})

    assert parsed(made, tmp_path).text == f"Two pumps run.\n\n{label}: Only one at night.\n\nOne tank."


def test_the_note_of_a_table_cell_follows_the_table(tmp_path):
    mark = '<w:r><w:footnoteReference w:id="2"/></w:r>'
    made = with_notes(document(table(row(cell(para(run("Delay") + mark)), cell(para(run("5 ms")))))), "footnotes", {"2": "One way."})

    assert parsed(made, tmp_path).text == "Delay | 5 ms\n\nFootnote: One way."


def test_headers_and_footers_are_read_as_far_as_they_are_shown(tmp_path):
    made = document(para(run("Two pumps.")))
    section = made.sections[0]
    section.header.paragraphs[0].text = "Pump manual"
    section.header._element.append(word_xml(control(para(run("Revision 4")))))
    section.first_page_header.paragraphs[0].text = "Approved"
    section.even_page_header.paragraphs[0].text = "Left page"
    section.first_page_footer.paragraphs[0].text = "Cover"
    made.add_section()
    made.add_section().footer.paragraphs[0].text = "Appendix"

    assert parsed(made, tmp_path).text == "Two pumps.\n\nPump manual\n\nRevision 4\n\nAppendix"
    section.different_first_page_header_footer = True
    made.settings.odd_and_even_pages_header_footer = True
    text = parsed(made, tmp_path).text
    assert all(text.count(words) == 1 for words in ("Pump manual", "Revision 4", "Approved", "Left page", "Cover", "Appendix"))


SMART_ART = (f'<dgm:dataModel {SMART} xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><dgm:ptLst>'
             + "".join(f'<dgm:pt modelId="{number}"{kind}><dgm:t><a:p><a:r><a:t>{text}</a:t></a:r></a:p></dgm:t></dgm:pt>'
                       for number, kind, text in ((0, ' type="doc"', ""), (3, "", "Open valve"), (1, "", "Fill tank"),
                                                  (4, "", "Slowly"), (9, ' type="pres"', "Layout"), (2, "", "Start pump")))
             + "</dgm:ptLst><dgm:cxnLst>"
             + "".join(f'<dgm:cxn srcId="{a}" destId="{b}" srcOrd="{n}"{kind}/>'
                       for a, b, n, kind in ((0, 3, 2, ""), (0, 1, 0, ""), (0, 2, 1, ""), (1, 4, 0, ""), (9, 1, 0, ' type="presOf"')))
             + "</dgm:cxnLst></dgm:dataModel>")
SMART_ART_TEXT = "Fill tank\n- Slowly\nStart pump\nOpen valve"


def test_the_steps_of_a_smartart_diagram_are_read_in_their_order(tmp_path):
    made = document()
    link = add_part(made, "/word/diagrams/data1.xml", SMART_ART, "diagramData")
    made.element.body.insert(0, word_xml(para(run("To start:") + f'<w:r><w:drawing><dgm:relIds {SMART} r:dm="{link}"/></w:drawing></w:r>')))
    made.element.body.insert(1, word_xml(para(run("Done."))))

    assert parsed(made, tmp_path).text == f"To start:\n\n{SMART_ART_TEXT}\n\nDone."


def test_the_steps_of_a_smartart_diagram_on_a_slide_are_read(tmp_path):
    from pptx import Presentation
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI
    made = Presentation()
    slide = made.slides.add_slide(made.slide_layouts[5])
    slide.shapes.title.text = "Pumps"
    link = slide.part.relate_to(Part(PackURI("/ppt/diagrams/data1.xml"), "application/xml", made.part.package, SMART_ART.encode()),
                                f"{R}/diagramData")
    slide.shapes._spTree.append(slide_xml(
        '<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="9" name="Steps"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
        '<p:xfrm><a:off x="0" y="0"/><a:ext cx="9" cy="9"/></p:xfrm><a:graphic><a:graphicData uri="diagram">'
        f'<dgm:relIds {SMART} r:dm="{link}"/></a:graphicData></a:graphic></p:graphicFrame>'))
    path = tmp_path / "pumps.pptx"
    made.save(str(path))

    assert SMART_ART_TEXT in parse_document(path).text


def test_a_chart_is_read_with_its_values(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    data = CategoryChartData()
    data.categories = ["Monday", "Tuesday"]
    data.add_series("Load", [4, 7.5])
    made = document()
    link = add_part(made, "/word/charts/chart1.xml", data.xml_bytes(XL_CHART_TYPE.COLUMN_CLUSTERED), "chart")
    made.element.body.insert(0, word_xml(para(f'<w:r><w:drawing><c:chart {CHART} r:id="{link}"/></w:drawing></w:r>')))

    text = parsed(made, tmp_path).text

    assert "Categories: Monday | Tuesday" in text and "Series Load: 4.0 | 7.5" in text


def test_an_inserted_file_that_cannot_be_read_is_named_in_a_note(tmp_path):
    made = document()
    link = add_part(made, "/word/afchunk.html", "<p>More about pumps</p>", "aFChunk")
    made.element.body.insert(0, word_xml(f'<w:altChunk r:id="{link}"></w:altChunk>'))

    with extraction_assets(tmp_path / "figures") as notes:
        parsed(made, tmp_path)

    assert notes == ["A file inserted into this Word document could not be read, and its text is missing. "
                     "Opening and saving the document in Word usually helps."]


def test_a_broken_link_to_a_diagram_does_not_stop_the_reading(tmp_path):
    with extraction_assets(tmp_path / "figures") as notes:
        text = text_of(tmp_path, para(run("Two pumps.") + f'<w:r><w:drawing><dgm:relIds {SMART} r:dm="rId99"/></w:drawing></w:r>'))
    assert text == "Two pumps."
    assert notes == ["A diagram of this document could not be read and is missing."]
