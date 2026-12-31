"""What was read for a broad question: told to the model that writes the answer, and to the person.

``reading`` is what the reading step noted about every file::

    {"files": {doc_id: {"name", "read", "total", "found", "passages", "tables"}},
     "set_aside": {doc_id: name},   # not read, because the summary didn't fit the question
     "passed_over": 3,              # files that others matched better than
     "everything": False}           # whether every file in scope was read to the end

``read`` of ``total`` sections were read, and ``found`` tells whether they have anything on the question.
``included`` holds the files whose whole text is in the evidence.
"""
from __future__ import annotations

NAMES_IN_RECORD, NAMES_IN_NOTICE = 60, 10


def completely(file: dict) -> bool:
    return file["read"] == file["total"]


def without_findings(reading: dict) -> set[str]:
    """Files that were read to the end and have nothing on the question. None if no file has
    anything, because then their text is all there is to answer from."""
    files = reading.get("files", {})
    if not any(f["found"] for f in files.values()):
        return set()
    return {doc_id for doc_id, f in files.items() if completely(f) and not f["found"]}


def _names(names, most: int, between: str) -> str:
    names = sorted((" ".join(str(n).split()) for n in names), key=str.lower)
    return between.join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def record(reading: dict, included: set[str]) -> str:
    """One line for each group of files, for the model that writes the answer."""
    files, aside = reading.get("files", {}), reading.get("set_aside", {})
    groups = {
        "Read completely, included in full": [], "Read completely, too long to include, see the notes": [],
        "Read completely, nothing on this question": [], "Read completely without finding anything, included in full": [],
        "Not read completely": [], "Included in full": [], "Not read, because the summary does not fit the question": [],
    }
    for doc_id, f in files.items():
        if not completely(f):
            groups["Not read completely"].append(f"{f['name']} ({f['read']} of {f['total']} sections read)")
        elif f["found"]:
            groups["Read completely, included in full" if doc_id in included
                   else "Read completely, too long to include, see the notes"].append(f["name"])
        else:
            groups["Read completely without finding anything, included in full" if doc_id in included
                   else "Read completely, nothing on this question"].append(f["name"])
    for doc_id, name in aside.items():
        groups["Included in full" if doc_id in included else "Not read, because the summary does not fit the question"].append(name)
    lines = [f"- {what}: {_names(names, NAMES_IN_RECORD, '; ')}" for what, names in groups.items() if names]
    if lines and reading.get("passed_over"):
        lines.append(f"- Not looked at, because others matched better: {reading['passed_over']} files")
    return "\n".join(["Reading record:", *lines]) if lines else ""


def notices(reading: dict, included: set[str]) -> list[str]:
    """What the person should know: which files were summarized or not read, why, and what that means."""
    files, aside = reading.get("files", {}), reading.get("set_aside", {})
    used = {doc_id: f for doc_id, f in files.items() if f["found"]}
    done = [doc_id for doc_id, f in used.items() if completely(f)]
    short = [doc_id for doc_id in done if doc_id not in included]
    result = []
    if short:
        names = _names((files[d]["name"] for d in short), NAMES_IN_NOTICE, ", ")
        if len(used) == 1:
            text = (f"{names} is too large for the model to take in at once. Sauron read it from beginning to end and "
                    "summarized what it says about your question.")
        else:
            which = f"{len(done)} of them" if len(done) < len(used) else "both" if len(used) == 2 else f"all {len(used)}"
            text = (f"The {len(used)} files used for this answer are too large together for the model to take in at once. "
                    f"Sauron read {which} from beginning to end")
            if full := len(done) - len(short):
                these = "this one says" if len(short) == 1 else f"these {len(short)} say"
                text += f". It used {full} in full and summarized what {these} about your question: {names}."
            else:
                text += f" and summarized what they say about your question: {names}."
        result.append(text + " For exact wording, open the cited source.")
    if skipped := [name for doc_id, name in aside.items() if doc_id not in included]:
        names, total = _names(skipped, NAMES_IN_NOTICE, ", "), len(files) + len(aside)
        result.append(
            f"1 of {total} files was not read, because its summary doesn't fit the question: {names}. "
            "Ask about it directly if it should be included." if len(skipped) == 1 else
            f"{len(skipped)} of {total} files were not read, because their summaries don't fit the question: {names}. "
            "Ask about one of them directly if it should be included.")
    return result


def shortened_again(names: list[str]) -> str:
    """The notes of all files together were too long, and a shorter version of them is used."""
    whose = (f"The summary of {names[0]} was still too large, so Sauron shortened it once more." if len(names) == 1 else
             f"The summaries of {len(names)} files were still too large, so Sauron shortened them once more.")
    return whose + " Small details may be missing. A narrower question gives more detail."
