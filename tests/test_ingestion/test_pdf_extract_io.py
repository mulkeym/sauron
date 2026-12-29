from pathlib import Path
import pytest
from src.ingestion.pdf_extract import extract_pdf

FIX = Path("tests/fixtures/pdf/two_page_table.pdf")


@pytest.mark.skipif(not FIX.exists(), reason="fixture missing")
def test_extract_pdf_digital_returns_grids_and_prose():
    result = extract_pdf(FIX)
    assert result.method in ("digital", "mixed")
    all_cells = [c for g in result.table_grids for row in g.rows for c in row]
    assert any("O-1" in c for c in all_cells)
    assert any("E-3" in c for c in all_cells)
    # multi-page same-header tables stitched into one grid
    grades = [g for g in result.table_grids if g.rows and "Grade" in g.rows[0][0]]
    assert len(grades) == 1


def test_extract_scanned_page_parses_html_tables(monkeypatch):
    from src.ingestion import pdf_extract

    class _Meta:
        def __init__(self, html=None): self.text_as_html = html

    class _El:
        def __init__(self, cat, text, html=None):
            self.category = cat
            self._text = text
            self.metadata = _Meta(html)
        def __str__(self): return self._text

    html = "<table><tr><td>Grade</td><td>Pay</td></tr><tr><td>E-1</td><td>2017</td></tr></table>"
    fake = [
        _El("Title", "Active Duty Pay"),
        _El("NarrativeText", "Monthly basic pay follows."),
        _El("Table", "Grade Pay E-1 2017", html),
    ]
    monkeypatch.setattr(pdf_extract, "_partition_scanned", lambda path, page_no: fake)

    blocks, tables = pdf_extract._extract_scanned_page(FIX, 0)
    assert any("Monthly basic pay" in b.text for b in blocks)
    assert len(tables) == 1
    assert ["E-1", "2017"] in tables[0].grid.rows


def test_digital_pdf_exposes_positioned_text_lines():
    sample = Path("test_fixtures/sample.pdf")
    result = extract_pdf(sample)
    assert result.layout_blocks
    assert all(block.bbox is not None for block in result.layout_blocks)
    assert all(block.page == 0 for block in result.layout_blocks)
    assert any("Expense Reporting" in block.text for block in result.layout_blocks)


def test_borderless_table_inference_does_not_slice_procedure_words():
    from pathlib import Path
    result = extract_pdf(Path(__file__).parents[1] / "fixtures/pdf/prose_procedure.pdf")
    text = " ".join(" ".join(block.text for block in result.prose_blocks).split())
    assert not result.table_grids
    assert "If the status is WAITING, check whether the maintenance window is active." in text
    assert "A missing window means the deployment should be deferred." in text
    assert "status READY and route tag 417" in text


def test_borderless_columns_between_words_are_not_rejected():
    from types import SimpleNamespace
    from src.ingestion.pdf_extract import _text_table_splits_words
    table = SimpleNamespace(cells=[(0, 0, 50, 20), (50, 0, 100, 20)], bbox=(0, 0, 100, 20))
    words = [dict(x0=5, x1=40, top=1, bottom=10), dict(x0=60, x1=95, top=1, bottom=10)]
    assert not _text_table_splits_words(SimpleNamespace(chars=[], extract_words=lambda: words), table)
    words += [dict(x0=45, x1=65, top=1, bottom=10), dict(x0=40, x1=60, top=11, bottom=18)]
    assert _text_table_splits_words(SimpleNamespace(chars=[], extract_words=lambda: words), table)


def _sheared_caption_line(text):
    """Position-only word spaces and overlapping synthetic-italic glyph boxes."""
    from pdfplumber.utils import extract_text
    chars, pen = [], 20.0
    for character in text:
        if character == ' ':
            pen += 1.776
            continue
        chars.append(dict(text=character, matrix=(1., 0., .2126, 1., pen, 100.),
                          adv=3., upright=True, size=8., x0=pen, x1=pen + 4.7008,
                          top=10., bottom=18., doctop=10., width=4.7008, height=8.))
        pen += 3.
    return dict(text=extract_text(chars), chars=chars, x0=20., x1=pen, top=10., bottom=18.)


@pytest.mark.parametrize('caption', [
    'Figure 3: Cisco Catalyst SD-WAN Portal Architecture',
    'Figure 2: Cisco Catalyst SD-WAN Portal Benefits and Operations',
    'Figure 13: QoS Information for the google-services Application',
    'Figure 7: IPv6 vManage eBGP API2 and iPhone',
])
def test_sheared_caption_uses_baseline_spacing(caption):
    from src.ingestion.pdf_extract import _layout_line_text, _page_layout_lines
    from types import SimpleNamespace
    line = _sheared_caption_line(caption)
    assert line['text'] == caption.replace(' ', '')  # reproduce old extraction
    assert _layout_line_text(line) == caption
    page = SimpleNamespace(chars=line["chars"], extract_text_lines=lambda **kwargs: [line])
    block, = _page_layout_lines(page, 22)
    assert block.text == caption and block.page == 22
    assert block.bbox == (20., 10., line['x1'], 18.)


def test_caption_spacing_preserves_existing_spaces_and_source_characters():
    from src.ingestion.pdf_extract import _layout_line_text
    line = _sheared_caption_line('Figure 1: SD-WAN QoS')
    line['text'] = 'Figure 1: SD-WAN QoS'
    assert _layout_line_text(line) == line['text']
    line['text'] += ' additional source text'
    assert _layout_line_text(line) == line['text']


@pytest.mark.parametrize('change', ['missing_matrix', 'rotated', 'not_sheared'])
def test_caption_spacing_leaves_unsupported_geometry_unchanged(change):
    from src.ingestion.pdf_extract import _layout_line_text
    line = _sheared_caption_line('Figure 1: SD-WAN')
    for c in line['chars']:
        if change == 'missing_matrix':
            c.pop('matrix')
        elif change == 'rotated':
            c['matrix'] = (0., 1., .2, 0., c['x0'], 100.)
        else:
            c['matrix'] = (1., 0., 0., 1., c['x0'], 100.)
    assert _layout_line_text(line) == line['text']


PAGE = ["Every branch router keeps two tunnels to the nearest hub site.",
        "Replace a failed router only after its serial number was approved.",
        [["Site type", "Uplink used first"], ["Small branch", "Broadband line"], ["Data center", "Private fibre"]],
        "The table above lists the uplink that each site type uses first."]


def read_pdf(path, **options):
    from tests.pdf_maker import make_pdf
    path.write_bytes(make_pdf([PAGE], **options))
    return extract_pdf(path)


def test_words_that_are_only_moved_apart_read_like_words_with_spaces(tmp_path):
    """Some programs save no space characters, so the gaps between letters have to tell."""
    with_spaces = read_pdf(tmp_path / "spaces.pdf")
    moved_apart = read_pdf(tmp_path / "gaps.pdf", spaces=False)
    assert moved_apart.prose_blocks[0].text == with_spaces.prose_blocks[0].text
    assert "Every branch router keeps two tunnels to the nearest hub site." in moved_apart.prose_blocks[0].text
    assert [b.text for b in moved_apart.layout_blocks] == [b.text for b in with_spaces.layout_blocks]
    assert moved_apart.table_grids[0].rows == PAGE[2]


def test_a_table_without_rules_reads_the_same_without_space_characters(tmp_path):
    from tests.pdf_maker import make_pdf
    rows = [("Site type", "Uplink used", "Backup line"), ("Small branch", "Broadband line", "Mobile network"),
            ("Data center", "Private fibre", "Second fibre"), ("Sales office", "Broadband line", "Mobile network"),
            ("Test lab", "Private fibre", "None at all")]
    found = []
    for spaces in (True, False):
        drawn = []
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                shown = f"({cell}) Tj" if spaces else "[(" + ") -278 (".join(cell.split(" ")) + ")] TJ"
                drawn.append(f"BT /F1 9 Tf {60 + 170 * c} {500 - 20 * r} Td {shown} ET")
        path = tmp_path / f"{spaces}.pdf"
        path.write_bytes(make_pdf([[]], before="\n".join(drawn)))
        result = extract_pdf(path)
        found.append(([g.rows for g in result.table_grids], [b.text for b in result.prose_blocks]))
    assert found[0] == found[1]
    assert "Broadband line" in str(found[1])


def test_spread_letters_stay_one_word_where_the_page_has_spaces(tmp_path):
    """The narrower gap would cut a widely spaced heading into letters."""
    heading = "BT /F1 9 Tf 1.8 Tc 40 830 Td (OVERVIEW) Tj 0 Tc ET"
    result = read_pdf(tmp_path / "heading.pdf", before=heading)
    assert result.prose_blocks[0].text.splitlines()[0] == "OVERVIEW"


LIMITS = [["Field", "Description"], ["Attempts before a pause", "Possible values: 1 through 40"],
          ["Length of the pause", "Possible values: 5 through 90"]]
SITES = [["Site type", "Uplink used first"], ["Small branch", "Broadband line"], ["Data center", "Private fibre"],
         ["Sales office", "Mobile network"], ["Test lab", "Leased line"]]


def read_pages(path, *pages, **options):
    from tests.pdf_maker import make_pdf
    path.write_bytes(make_pdf(pages, **options))
    return extract_pdf(path)


def test_a_table_that_is_too_small_to_be_stored_stays_in_the_text_where_it_was(tmp_path):
    result = read_pages(tmp_path / "small.pdf", ["Set these options for the test console.", LIMITS, "Save the page when this is done."])
    [page] = result.prose_blocks
    assert page.text.split("\n") == [
        "Set these options for the test console.", "Field | Description",
        "Attempts before a pause | Possible values: 1 through 40", "Length of the pause | Possible values: 5 through 90",
        "Save the page when this is done."]
    # The positioned lines are what the text is built from when the page also has a picture.
    assert "\n".join(b.text for b in result.layout_blocks) == page.text
    assert all(b.bbox for b in result.layout_blocks)


def test_a_table_that_is_stored_is_not_repeated_in_the_text(tmp_path):
    result = read_pages(tmp_path / "stored.pdf", ["Each site type has one preferred uplink.", SITES])
    assert result.prose_blocks[0].text == "Each site type has one preferred uplink."
    assert result.table_grids[0].rows == SITES


def test_parts_of_a_table_on_two_pages_count_as_one_table(tmp_path):
    first, second = SITES[:3], [SITES[0], *SITES[3:]]
    result = read_pages(tmp_path / "parts.pdf", ["Each site type has one preferred uplink.", first],
                        [second, "All other sites have to ask for an uplink."])
    assert [g.rows for g in result.table_grids] == [SITES]
    assert [b.text for b in result.prose_blocks] == [
        "Each site type has one preferred uplink.", "All other sites have to ask for an uplink."]


def tables_of(path, *pages, **options):
    return [grid.rows for grid in read_pages(path, *pages, **options).table_grids]


def test_running_titles_and_a_page_number_in_a_box_do_not_cut_a_table_in_two(tmp_path):
    """The box, with an empty cell beside the number, looks like a table of its own, and the title at the top names another section on each page."""
    result = read_pages(tmp_path / "running.pdf",
                        ["Plan the uplinks", 600, "Each site type has one preferred uplink.", SITES[:2], 50, [["4", ""]]],
                        ["Look up a site type", 740, [SITES[0], SITES[2]], 50, [["5", ""]]],
                        ["Look up a contact", 740, [SITES[0], *SITES[3:]], "All other sites have to ask.", 50, [["6", ""]]])
    assert [(grid.rows, grid.row_pages) for grid in result.table_grids] == [(SITES, [1, 1, 2, 3, 3])]
    assert [block.text.splitlines()[-1] for block in result.prose_blocks] == ["4", "5", "6"], "the page numbers stay in the text"


def test_a_company_box_at_the_top_of_every_page_does_not_cut_a_table_in_two(tmp_path):
    def box(page):
        return [["Example company", "Network handbook"], ["Internal", f"Page {page} of 2"], ["Owner", "Network team"]]
    assert tables_of(tmp_path / "box.pdf", [box(1), 500, SITES[:3]], [box(2), 700, [SITES[0], *SITES[3:]]]) == [box(1), SITES, box(2)]


@pytest.mark.parametrize("pages", [
    [["Uplinks in the north.", SITES, "Uplinks in the south.", SITES]],
    [[SITES, "Uplinks in the south follow."], [SITES]],
    [[SITES], ["Uplinks in the south.", SITES]],
    [[SITES], ["Nothing to set here."], [SITES]],
], ids=["same page", "text after the first", "text before the second", "a page between"])
def test_tables_that_only_share_their_column_titles_stay_apart(tmp_path, pages):
    assert tables_of(tmp_path / "two.pdf", *pages) == [SITES, SITES]


BOLD = [tuple(SITES[0]), *SITES[1:]]


def test_a_table_goes_on_without_its_column_titles(tmp_path):
    """Word only repeats them if it is told to."""
    assert tables_of(tmp_path / "untitled.pdf", ["Uplinks", 600, BOLD[:3]], [740, BOLD[3:]]) == [SITES]


@pytest.mark.parametrize("second", [
    [("Port", "Purpose"), ["ge0", "uplink"], ["ge1", "spare"]],
    [["Port", "Purpose", "Speed"], ["ge0", "uplink", "fast"], ["ge1", "spare", "slow"]],
], ids=["its own column titles", "other columns"])
def test_another_table_at_the_top_of_the_next_page_stays_apart(tmp_path, second):
    assert tables_of(tmp_path / "next.pdf", ["Uplinks", 600, BOLD], [740, second]) == [SITES, [list(row) for row in second]]


def test_rows_in_other_columns_are_not_added_to_a_table(tmp_path):
    parts = ["Uplinks", 600, BOLD[:3]], [740, BOLD[3:]]
    assert tables_of(tmp_path / "wide.pdf", *parts, first_column={1: 200, 2: 200}) == [SITES]
    assert tables_of(tmp_path / "moved.pdf", *parts, first_column={1: 200, 2: 230}) == [SITES[:3], SITES[3:]]
    no_uplinks = [740, [["Sales office", ""], ["Test lab", ""]]]  # an empty column is left out
    assert tables_of(tmp_path / "empty.pdf", parts[0], no_uplinks) == [SITES[:3], [["Sales office"], ["Test lab"]]]


def test_it_is_not_guessed_whether_a_table_goes_on(tmp_path):
    """Without bold column titles, a first row could be either titles or data."""
    second = [["Port", "Purpose"], ["ge0", "uplink"], ["ge1", "spare"]]
    assert tables_of(tmp_path / "unknown.pdf", ["Uplinks", 600, SITES], [740, second]) == [SITES, second]


def test_a_page_with_nothing_but_a_small_table_has_text(tmp_path):
    result = read_pages(tmp_path / "only.pdf", ["The options follow on the next page."], [LIMITS])
    assert "Length of the pause | Possible values: 5 through 90" in result.prose_blocks[1].text
    assert result.prose_blocks[1].page == 1


def read_scans(monkeypatch, *pages):
    """Each page is what OCR found on it: a kind, a text and, for a table, its rows."""
    from types import SimpleNamespace
    from src.ingestion import pdf_extract

    class Element(SimpleNamespace):
        def __str__(self):
            return self.text

    def element(category, text, rows=None):
        html = rows and "<table>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>"
        return Element(category=category, text=text, metadata=SimpleNamespace(text_as_html=html))
    monkeypatch.setattr(pdf_extract, "DIGITAL_MIN_CHARS", 10**9)
    monkeypatch.setattr(pdf_extract, "_partition_scanned",
                        lambda path, page_no: [element(*found) for found in pages[page_no]] if page_no < len(pages) else [])
    return extract_pdf(FIX)


def test_a_table_on_two_scanned_pages_is_one_table(monkeypatch):
    """OCR doesn't tell whether a line is a running title, so the table titles and the order count."""
    result = read_scans(monkeypatch, [("Title", "Uplinks"), ("Table", "x", SITES[:3]), ("NarrativeText", "Page 1")],
                        [("Title", "Example company"), ("Table", "y", [SITES[0], *SITES[3:]]), ("Table", "z", SITES)])
    assert [(grid.rows, grid.row_pages) for grid in result.table_grids] == [(SITES, [1, 1, 1, 2, 2]), (SITES, [2] * 5)]


def test_small_and_unreadable_tables_of_a_scanned_page_stay_in_the_text(monkeypatch):
    result = read_scans(monkeypatch, [("Title", "Console options"), ("Table", "x", LIMITS), ("Table", "Port 8 is reserved"),
                                      ("Table", "y", SITES), ("NarrativeText", "Save the page.")])
    assert [b.text for b in result.prose_blocks if b.page == 0] == [
        "Console options", "Field | Description\nAttempts before a pause | Possible values: 1 through 40\n"
        "Length of the pause | Possible values: 5 through 90", "Port 8 is reserved", "Save the page."]
