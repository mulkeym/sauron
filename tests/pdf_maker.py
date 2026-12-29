"""Small made-up PDFs for tests, written by hand so no PDF library is needed."""


def make_pdf(pages, *, spaces=True, before="", first_column=None):
    """A page is a list of text lines and tables. A table is a list of rows, drawn with rules.
    A row given as a tuple is set in bold. A number goes on at that height, from the bottom.

    Without ``spaces``, words are only moved apart, as some programs save them.
    ``before`` is drawn first on every page. ``first_column`` maps a page, from 1, to the
    width of the first column of its tables; without it all columns are equally wide.
    """
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", None,
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"]
    kids = []
    for number, page in enumerate(pages, 1):
        top, drawing = 810, [before] if before else []

        def write(x, y, text, font="F1"):
            text = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
            shown = f"({text}) Tj" if spaces else "[(" + ") -278 (".join(text.split(" ")) + ")] TJ"
            drawing.append(f"BT /{font} 9 Tf {x} {y} Td {shown} ET")
        for item in page:
            if isinstance(item, int):
                top = item
                continue
            if isinstance(item, str):
                write(40, top, item)
                top -= 12
                continue
            count, bottom = len(item[0]), top - 18 * len(item)
            first = (first_column or {}).get(number, 500 / count)
            edges = [40, *(40 + first + c * (500 - first) / max(count - 1, 1) for c in range(count - 1)), 540]
            for r, row in enumerate(item):
                for c, cell in enumerate(row):
                    write(4 + edges[c], top - 18 * r - 12, cell, "F2" if isinstance(row, tuple) else "F1")
            for r in range(len(item) + 1):
                drawing.append(f"40 {top - 18 * r} m 540 {top - 18 * r} l S")
            for x in edges:
                drawing.append(f"{x} {top} m {x} {bottom} l S")
            top = bottom - 24
        content = "\n".join(drawing)
        objects.append(f"<< /Length {len(content)} >>\nstream\n{content}\nendstream")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {len(objects)} 0 R "
                       "/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> >>")
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = "%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n" + "".join(f"{at:010d} 00000 n \n" for at in offsets)
    return (out + f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF").encode("latin-1")
