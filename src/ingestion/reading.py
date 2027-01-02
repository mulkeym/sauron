"""What was read of a file, and what is missing, in words for the people who look after it.

``facts`` are kept with each document. Warnings are written for whoever runs Sauron; the
ones that mean something is missing are told here with what to do about it.
"""
from __future__ import annotations

import re
from pathlib import Path
from src.branding import brand, branded

WAITS = "Waiting for its turn"  # reported while another file is being read
TYPES = "PDF, Word, PowerPoint, Excel, Visio (.vsdx), text or configuration files"

# A warning about something missing: what to say, and what to do. "{0}" is the warning itself.
_MISSING = [
    (r"PDF table extraction; using flat text failed",
     "This file could be read only as plain text, without its tables and pictures.",
     "Read it again. If that doesn't help, save it as a new PDF and replace the file."),
    (r"(PDF|Office|Spreadsheet) figure extraction failed", "The pictures in this file couldn't be read.", "Read it again."),
    (r"Spreadsheet table extraction failed", "The tables in this file couldn't be read as tables, only as text.",
     "Save the file again in Excel and replace it."),
    (r"Figure collection limit reached|figure storage budget was reached",
     "This file has more pictures than Sauron keeps for one file. The rest are missing.",
     "Split the file, or ask an administrator to raise the limit."),
    (r"\d+ pictures? (is|are) only linked", "{0}", "Insert them into the document itself and replace the file."),
    (r"\d+ pictures? could not be read", "{0}", "Save them as PNG in the document and replace the file."),
    (r"A figure could not be retained", "A picture couldn't be stored, so answers can't show it.", "Read it again."),
    (r"Visio PNG", "The drawings couldn't be turned into pictures. Answers use their text only.",
     "Save the file again in Visio and replace it, or ask an administrator."),
]
_UNDESCRIBED = re.compile(r"(\d+) stored figure\(s\) have no completed visual analysis")

# A file that wasn't read at all.
_FAILURES = [
    (r"Only modern \.vsdx", "This is an older Visio format, which Sauron can't read.",
     "Open it in Visio, save it as .vsdx and upload it again."),
    (r"protected with a password", "This PDF is protected with a password.",
     "Save a copy without the password and upload that."),
    (r"appears to be a binary file", "Sauron can't read {type} files.", f"Upload {TYPES}."),
    (r"PDFPageCountError|PackageNotFoundError|BadZipFile|no item named|Invalid EMF header",
     "This file is damaged, or isn't what its name says.",
     "Open it on your computer. If it opens there, save it again and upload that copy."),
    (r"memory limit|result exceeds the configured size", "This file needs more memory than Sauron may use for one file.",
     "Split it into smaller files, or ask an administrator."),
    (r"time limit", "Reading this file took too long, so Sauron stopped.", "Split it into smaller files, or ask an administrator."),
    (r"No text was found", "No text was found in this file.", "Check that it is the right one. If it is a scan, scan it more sharply."),
    (r"Original exceeds configured storage limit", "This file is larger than the originals Sauron keeps.",
     "Split it into smaller files, or ask an administrator to raise the limit."),
    (r"original file is missing or damaged", "Sauron no longer has the original of this file.", "Replace it with the file you have."),
]


def page_message(page: int, total: int) -> str:
    """What the reading process reports. ``page_of`` understands it."""
    return f"Reading page {page} of {total}"


def page_of(message: str) -> tuple[int, int] | None:
    found = re.fullmatch(r"Reading page (\d+) of (\d+)", message)
    return (int(found[1]), int(found[2])) if found else None


def listed(items) -> str:
    items = [str(item) for item in items]
    return " and ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


def _figures(prepared) -> list:
    return prepared.pdf.figure_records if prepared.pdf else prepared.office.figures if prepared.office else []


def missing_pages(prepared) -> list[int]:
    """From 1. A page that only shows a picture isn't missing if the picture was described."""
    if prepared.pdf is None:
        return []
    described = {f.page for f in prepared.pdf.figure_records if f.analysis_status != "unavailable"}
    return sorted(page + 1 for page in {*prepared.pdf.unread, *(set(prepared.pdf.bare) - described)})


def missing_note(pages: list[int]) -> str:
    return f"Page{'s' if len(pages) > 1 else ''} {listed(pages)} couldn't be read." if pages else ""


def _problems(prepared) -> list[dict]:
    found = []
    if note := missing_note(missing_pages(prepared)):
        found.append({"why": note, "fix": "Answers leave this out. If this is a scan, scan them again more sharply and replace the file."})
    for warning in prepared.warnings:
        if undescribed := _UNDESCRIBED.match(warning):
            one = undescribed[1] == "1"
            found.append({"why": f"{undescribed[1]} picture{' has' if one else 's have'} no description, so answers find "
                                 f"{'it' if one else 'them'} only by the text around {'it' if one else 'them'}.", "fix": "Read it again."})
        for pattern, why, fix in _MISSING:
            if re.search(pattern, warning):
                problem = {"why": branded(why).replace("{0}", warning), "fix": branded(fix)}
                if problem not in found:
                    found.append(problem)
                break
    return found


def facts(prepared) -> dict:
    """Counted in pages, slides or sheets; a Word file has no fixed pages. ``pictures`` are the
    pages or slides with a picture, ``figures`` how many there are."""
    parsed, figures = prepared.parsed, _figures(prepared)
    unit, pages = "", 0
    if parsed.doc_type == "pdf":
        unit, pages = "page", (prepared.pdf.pages if prepared.pdf else 0) or parsed.metadata.get("pages", 0)
    elif parsed.doc_type == "vsdx":
        unit, pages = "page", len(parsed.metadata.get("visio_pages", []))
    elif parsed.doc_type == "pptx":
        unit, pages = "slide", parsed.metadata.get("slides", 0)
    elif parsed.doc_type in ("xlsx", "xls", "csv", "tsv"):
        unit, pages = "sheet", len(parsed.metadata.get("sheet_names", [])) or 1
    places = {f.slide if unit == "slide" else f.page for f in figures} if unit in ("page", "slide") else set()
    grids = [*prepared.spreadsheet_grids, *(prepared.pdf.table_grids if prepared.pdf else []),
             *(prepared.office.table_grids if prepared.office else [])]
    return {"unit": unit, "pages": pages, "figures": len(figures), "pictures": sorted(p + 1 for p in places if p is not None),
            "tables": len(grids), "missing": missing_pages(prepared), "problems": _problems(prepared)}


def explain(error, filename: str, repeat: str = "Upload it again") -> dict:
    """Why a file couldn't be read, and what to do. Details for administrators stay in the log."""
    for pattern, why, fix in _FAILURES:
        if re.search(pattern, str(error)):
            return {"why": branded(why).replace("{type}", Path(filename).suffix.lower() or "such"), "fix": branded(fix)}
    return {"why": f"Something went wrong while {brand} was reading this file.",
            "fix": f"{repeat}. If that fails too, ask an administrator: {brand}'s queue shows the reason."}
