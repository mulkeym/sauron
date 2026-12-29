"""What a Word file or a slide says in its XML: text, tables, pictures, notes and diagrams.

python-docx leaves out the text of content controls, text boxes, fields, notes, tracked
insertions and more. Here everything the document shows is read once and in its order.
What it doesn't show is left out: deleted text and the prompts of empty controls.
"""
from __future__ import annotations

import logging
from collections import defaultdict

logger = logging.getLogger(__name__)

_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MATH = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_ART = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_DIAGRAM = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
_CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
_COMPATIBILITY = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_RELATIONSHIP = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

PARAGRAPH, TABLE = _WORD + "p", _WORD + "tbl"
SMART_ART = _DIAGRAM + "relIds"
_PICTURE = _ART + "blip"
_OLDER_PICTURE = "{urn:schemas-microsoft-com:vml}imagedata"  # also the preview of an embedded object
_FRAMES = {_WORD + "drawing", _WORD + "pict", _WORD + "object"}
_CONTROL = _WORD + "sdt"
# Elements that only stand around paragraphs, rows, cells or text.
_WRAPPERS = {_CONTROL, *(_WORD + name for name in ("sdtContent", "customXml", "smartTag", "ins", "moveTo"))}
_NOT_SHOWN = {_WORD + name for name in ("del", "moveFrom", "pPr", "rPr", "sdtPr")}
_CHARACTERS = {_WORD + "tab": "\t", _WORD + "ptab": "\t", _WORD + "cr": "\n", _WORD + "noBreakHyphen": "-"}

# The characters of the fonts that Word offers for symbols, by their number in the font.
# https://www.unicode.org/Public/MAPPINGS/VENDORS/ADOBE/symbol.txt
_SYMBOL = {
    **{code: chr(code) for code in range(0x20, 0x40)},
    0x22: "∀", 0x24: "∃", 0x27: "∋", 0x2A: "∗", 0x2D: "−",
    **dict(enumerate("≅ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ[∴]⊥_", 0x40)),
    **dict(enumerate("αβχδεφγηιϕκλμνοπθρστυϖωξψζ{|}∼", 0x61)),
    **dict(enumerate("€ϒ′≤⁄∞ƒ♣♦♥♠↔←↑→↓°±″≥×∝∂•÷≠≡≈…", 0xA0)),
    **dict(enumerate("ℵℑℜ℘⊗⊕∅∩∪⊃⊇⊄⊂⊆∈∉∠∇®©™∏√⋅¬∧∨⇔⇐⇑⇒⇓", 0xC0)),
    0xE2: "®", 0xE3: "©", 0xE4: "™", 0xE5: "∑", 0xF2: "∫",
}
# https://www.alanwood.net/demos/wingdings.html
_WINGDINGS = {
    0x6C: "●", 0x6E: "■", 0x6F: "□", 0x71: "❑", 0x9F: "•", 0xA7: "▪", 0xA8: "◻", 0xD8: "➢",
    0xDF: "←", 0xE0: "→", 0xE1: "↑", 0xE2: "↓", 0xE7: "←", 0xE8: "→",
    0xEF: "⇦", 0xF0: "⇨", 0xF1: "⇧", 0xF2: "⇩", 0xF3: "⬄", 0xFB: "✘", 0xFC: "✔", 0xFD: "☒", 0xFE: "☑",
}
_WINGDINGS_2 = {0x4F: "✗", 0x50: "✓", 0x51: "☒", 0x52: "☑", 0x53: "☒", 0x54: "☒", 0xA2: "■", 0xA3: "□"}
_SYMBOL_FONTS = {"symbol": _SYMBOL, "wingdings": _WINGDINGS, "wingdings 2": _WINGDINGS_2}
UNKNOWN = "\N{REPLACEMENT CHARACTER}"

# A longer text in merged cells is given once, not for each column and row it covers.
_SHORT = 60


# --- pictures --------------------------------------------------------------------

def image_nodes(element):
    """Yield ``(XML node, relationship id)`` of the pictures in an Office element."""
    for node in element.iter(_PICTURE, _OLDER_PICTURE):
        rel_id = _picture_link(node)
        if rel_id and not _is_second_copy(node):
            yield node, rel_id


def _picture_link(node) -> str | None:
    return node.get(_RELATIONSHIP + ("embed" if node.tag == _PICTURE else "id"))


def _is_second_copy(node) -> bool:
    """Whether an older format repeats a picture that is there in the newer one too."""
    for parent in node.iterancestors(_COMPATIBILITY + "Fallback"):
        for choice in parent.itersiblings(_COMPATIBILITY + "Choice", preceding=True):
            if next(image_nodes(choice), None):
                return True
    return False


def word_images(element) -> list[tuple[str, str]]:
    """Return ``(relationship id, alternative text)`` of the pictures in a Word element."""
    return [(rel_id, _alt_text(node)) for node, rel_id in image_nodes(element)]


def _alt_text(node) -> str:
    alt_text = ""
    while node is not None:
        if node.tag in _FRAMES:
            for prop in node.iter("{*}docPr"):
                return (prop.get("descr") or prop.get("title") or "").strip()
            return alt_text
        alt_text = alt_text or (node.get("alt") or "").strip()  # of an older shape
        node = node.getparent()
    return alt_text


# --- text ------------------------------------------------------------------------

class OfficePart:
    """Reads one part of a Word file, such as its body or a page header, or the diagrams of a slide."""

    def __init__(self, part):
        self.part = part
        self._notes: list[str] = []

    def blocks(self, element):
        """Yield the paragraphs and tables of an element, also those in content controls."""
        for node in element:
            if node.tag in (PARAGRAPH, TABLE):
                yield node
            elif node.tag == _COMPATIBILITY + "AlternateContent":
                yield from self._shown(node, self.blocks)
            elif node.tag in _WRAPPERS and not _is_prompt(node):
                yield from self.blocks(node)
            elif node.tag == _WORD + "altChunk":
                _tell("A file inserted into this Word document could not be read, and its text is missing. "
                      "Opening and saving the document in Word usually helps.")

    def pieces(self, element):
        """Yield ``(kind, value)`` for what a paragraph shows, in its order.

        The kinds: "text", "picture" (relationship id, alternative text), "box" (the element
        with the contents of a text box) and "aside" (the text of a diagram or chart).
        """
        for node in element:
            tag = node.tag
            if tag in _NOT_SHOWN or not isinstance(tag, str) or _is_prompt(node):
                continue
            if tag in (_WORD + "t", _MATH + "t"):
                if node.text:
                    yield "text", node.text
            elif tag in _CHARACTERS:
                yield "text", _CHARACTERS[tag]
            elif tag == _WORD + "br":
                if node.get(_WORD + "type", "textWrapping") == "textWrapping":  # not a new page
                    yield "text", "\n"
            elif tag == _WORD + "sym":
                yield "text", _symbol(node)
            elif tag == _WORD + "ffData":
                yield "text", _form_field(node)
            elif tag in (_PICTURE, _OLDER_PICTURE):
                if rel_id := _picture_link(node):
                    yield "picture", (rel_id, _alt_text(node))
            elif tag == _WORD + "txbxContent":
                yield "box", node
            elif tag == SMART_ART:
                yield "aside", self.diagram(node)
            elif tag == _CHART + "chart":
                yield "aside", self._linked("chart", node.get(_RELATIONSHIP + "id"), _chart)
            elif tag in (_WORD + "footnoteReference", _WORD + "endnoteReference"):
                self._notes.append(self._note(node))
            elif tag == _COMPATIBILITY + "AlternateContent":
                yield from self._shown(node, self.pieces)
            elif tag.startswith(_MATH):
                yield "text", self._formula(node)
            else:
                yield from self.pieces(node)

    @staticmethod
    def _shown(node, read) -> list:
        """What the first of several versions of the same thing gives; the older one comes last."""
        for version in node:
            if found := list(read(version)):
                return found
        return []

    def line(self, element) -> str:
        """The text of a paragraph itself, without text boxes and diagrams."""
        return "".join(value for kind, value in self.pieces(element) if kind == "text")

    def texts(self, element):
        """Yield the text of each paragraph, table, text box and diagram of an element."""
        for block in self.blocks(element):
            if block.tag == TABLE:
                yield self.table(block)
                continue
            line, others = [], []
            for kind, value in self.pieces(block):
                if kind == "text":
                    line.append(value)
                elif kind == "box":
                    others.extend(self.texts(value))
                elif kind == "aside":
                    others.append(value)
            yield from filter(None, ("".join(line).strip(), *others))

    def take_notes(self) -> list[str]:
        """The foot and endnotes of the text read since the last call."""
        notes, self._notes = self._notes, []
        return [note for note in notes if note]

    def table(self, table) -> str:
        """A table with one line for each row, and every value in its column.

        A merged cell counts for each column and row it covers.
        """
        rows: list[list[str] | str] = []
        above: dict[int, str] = {}  # the merged cells that may go on in the next row
        for row in _inside(table, _WORD + "tr"):
            values = [""] * _number(row, "trPr/gridBefore", 0)
            cells = list(_inside(row, _WORD + "tc"))
            for cell in cells:
                column, merged = len(values), cell.find(f"{_WORD}tcPr/{_WORD}vMerge")
                text = "" if any(map(_is_prompt, cell.iterancestors(_CONTROL))) else "\n".join(self.texts(cell))
                goes_on = merged is not None and merged.get(_WORD + "val", "continue") == "continue"
                if goes_on:
                    text = _again(above.get(column, ""))
                if merged is None:
                    above.pop(column, None)
                elif not goes_on:
                    above[column] = text
                values += [text] + [_again(text)] * (_number(cell, "tcPr/gridSpan", 1) - 1)
            whole = len(cells) == 1 and not _number(row, "trPr/gridBefore", 0)
            rows.append(values[0] if whole else values)
        # Columns that are empty in all rows only make space.
        used = sorted({n for row in rows if isinstance(row, list) for n, value in enumerate(row) if value})
        lines = []
        for row in rows:
            values = [row] if isinstance(row, str) else [row[n] for n in used if n < len(row)]
            while values and not values[-1]:
                values.pop()
            if values:
                lines.append(" | ".join(values))
        return "\n".join(lines)

    def diagram(self, node) -> str:
        """The texts of a SmartArt diagram in the order of their steps."""
        return self._linked("diagram", node.get(_RELATIONSHIP + "dm"), _smart_art)

    def _note(self, node) -> str:
        kind = "footnote" if node.tag == _WORD + "footnoteReference" else "endnote"
        number = node.get(_WORD + "id")

        def read(part):
            for note in _xml(part).iter(_WORD + kind):
                if note.get(_WORD + "id") == number:
                    return f"{kind.capitalize()}: " + "\n".join(OfficePart(part).texts(note))
            raise KeyError(number)
        links = [rel_id for rel_id, rel in self.part.rels.items() if rel.reltype.endswith(f"/{kind}s")]
        return self._linked(kind, links[0] if links else None, read)

    def _linked(self, what, rel_id, read) -> str:
        try:
            return read(self.part.rels[rel_id].target_part)
        except Exception as exc:
            logger.warning("A %s could not be read: %s: %s", what, type(exc).__name__, exc)
            _tell(f"A {what} of this document could not be read and is missing.")
            return ""

    def _formula(self, node) -> str:
        def part(name):
            return "".join(self.line(element) for element in node.findall(_MATH + name))

        def sign(name, default):
            found = node.find(f"{node.tag}Pr/{_MATH}{name}")
            return default if found is None else found.get(_MATH + "val", "")
        kind = node.tag[len(_MATH):]
        if kind == "f":
            return f"({part('num')})/({part('den')})"
        if kind in ("sSup", "sSub", "sSubSup", "nary"):
            base = sign("chr", "∫") if kind == "nary" else part("e")
            low, high = part("sub"), part("sup")
            return base + (f"_({low})" if low else "") + (f"^({high})" if high else "") + (part("e") if kind == "nary" else "")
        if kind == "rad":
            return f"{part('deg')}√({part('e')})"
        if kind == "d":
            return sign("begChr", "(") + ", ".join(self.line(e) for e in node.findall(_MATH + "e")) + sign("endChr", ")")
        return self.line(node)


def _tell(message: str) -> None:
    from src.figures.storage import asset_warning
    asset_warning(message)


def _is_prompt(node) -> bool:
    """Whether a content control is still empty and shows what to fill in."""
    return node.tag == _CONTROL and node.find(f"{_WORD}sdtPr/{_WORD}showingPlcHdr") is not None


def _inside(element, tag):
    """Yield the rows of a table or the cells of a row, also those in content controls."""
    for node in element:
        if node.tag == tag:
            yield node
        elif node.tag in _WRAPPERS:
            yield from _inside(node, tag)


def _number(element, path: str, default: int) -> int:
    found = element.find("/".join(_WORD + name for name in path.split("/")))
    value = "" if found is None else found.get(_WORD + "val", "")
    return min(int(value), 100) if value.isdigit() else default  # Word allows 63 columns


def _again(text: str) -> str:
    return text if len(text) <= _SHORT else ""


def _symbol(node) -> str:
    try:
        code = int(node.get(_WORD + "char", ""), 16)
    except ValueError:
        return UNKNOWN
    font = _SYMBOL_FONTS.get((node.get(_WORD + "font") or "").lower())
    if font is not None:
        return font.get(code & 0xFF, UNKNOWN)
    return UNKNOWN if 0xE000 <= code <= 0xF8FF else chr(code)  # those mean something else in each font


def _form_field(node) -> str:
    """A tick box or a choice of an older form; what was typed into a field is ordinary text."""
    def value(path):
        found = node.find("/".join(_WORD + name for name in path.split("/")))
        return None if found is None else found.get(_WORD + "val", "1")
    if node.find(_WORD + "checkBox") is not None:
        ticked = value("checkBox/checked") or value("checkBox/default") or "0"
        return "☐" if ticked in ("0", "false", "off") else "☒"
    choices = [entry.get(_WORD + "val", "") for entry in node.iter(_WORD + "listEntry")]
    chosen = int(value("ddList/result") or value("ddList/default") or 0)
    return choices[chosen] if chosen < len(choices) else ""


def _xml(part):
    from docx.oxml import parse_xml
    return parse_xml(part.blob)


def _smart_art(part) -> str:
    root = _xml(part)
    points = {point.get("modelId"): point for point in root.iter(_DIAGRAM + "pt")
              if point.get("type", "node") in ("node", "asst", "doc")}
    below = defaultdict(list)
    for link in root.iter(_DIAGRAM + "cxn"):
        if link.get("type", "parOf") == "parOf":
            below[link.get("srcId")].append((int(link.get("srcOrd", 0)), link.get("destId")))
    lines = []

    def add(number, depth):
        point = points.pop(number, None)  # each once, also if the links go in a circle
        if point is None:
            return
        text = " ".join("".join(t.text or "" for t in p.iter(_ART + "t")) for p in point.iter(_ART + "p")).strip()
        if text:
            lines.append(("  " * (depth - 1) + "- " if depth > 0 else "") + text)
        for _, child in sorted(below[number]):
            add(child, depth + 1)
    for number in [number for number, point in points.items() if point.get("type") == "doc"]:
        add(number, -1)
    for number in list(points):
        add(number, 0)
    return "\n".join(lines)


def _chart(part) -> str:
    from pptx.chart.chart import Chart
    from pptx.oxml import parse_xml
    return chart_text(Chart(parse_xml(part.blob), None))


def chart_text(chart) -> str:
    """Extract chart categories and series values without needing a screenshot."""
    parts = ["[Chart]"]
    try:
        if chart.has_title and chart.chart_title.has_text_frame:
            title = chart.chart_title.text_frame.text.strip()
            if title:
                parts.append(f"Title: {title}")
    except Exception:
        pass
    try:
        categories = []
        if len(chart.plots) > 0:
            categories = [str(c.label) for c in chart.plots[0].categories]
        if categories:
            parts.append("Categories: " + " | ".join(categories))
    except Exception:
        pass
    try:
        for series in chart.series:
            name = str(getattr(series, "name", "") or "Series")
            values = ["" if v is None else str(v) for v in series.values]
            parts.append(f"Series {name}: " + " | ".join(values))
    except Exception:
        pass
    parts.append("[/Chart]")
    return "\n".join(parts) if len(parts) > 2 else ""
