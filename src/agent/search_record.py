"""What was searched for an answer: told to the model that writes it, and to the person.

``search`` is what the search noted::

    {"files": 9,           # that were searched, or None if there was no restriction
     "ranked": 120, "checked": 48, "useful": 31, "names": [files with something on the question],
     "unchecked": 0,       # used without a check
     "stopped": False,     # by the time limit, which is "limit" seconds
     "fell_back": False,   # to the built-in reranker
     "unranked": False,    # no reranker worked
     "in_notes": []}       # keys of the passages that notes were made of, because they are too long together
"""
from __future__ import annotations

from src.branding import brand, branded
from src.audit.statistics import duration
from src.retrieval.reranker import FELL_BACK

NAMES_IN_RECORD, NAMES_IN_NOTICE = 60, 10


def count(number: int, thing: str) -> str:
    return f"{number:,} {thing}{'' if number == 1 else 's'}"


def names_of(names, most: int, between: str = ", ") -> str:
    names = sorted((" ".join(str(n).split()) for n in names), key=str.lower)
    return between.join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def record(search: dict) -> str:
    """For the model that writes the answer, so that it doesn't guess what was searched."""
    if not search:
        return ""
    where = f"{count(search['files'], 'file')} searched." if search["files"] is not None else "All files searched."
    if not search["useful"]:
        return f"Search record: {where} None of the {search['checked']:,} best matching passages clearly answers the question. The closest ones follow."
    lines = [f"Search record: {where} {count(search['useful'], 'passage')} from {count(len(search['names']), 'file')} "
             f"{'has' if search['useful'] == 1 else 'have'} something on the question: {names_of(search['names'], NAMES_IN_RECORD, '; ')}."]
    if search["in_notes"]:
        lines.append("They are too long to include in full, so there are notes on all of them.")
    lines.append("The search stopped at its time limit, so there may be more." if search["stopped"] else
                 "The passages that match less well were checked too, until nothing more was found.")
    return " ".join(lines)


def notices(search: dict) -> list[str]:
    result = []
    if search["stopped"]:
        result.append(f"The search stopped at its time limit of {duration(search['limit'])}, so this answer may be incomplete. By then, "
                      f"{search['checked']:,} of the {search['ranked']:,} best matching passages had been checked. A narrower question "
                      "needs less time. The administrator can change the limit under Settings, Models.")
    if search["unchecked"]:
        result.append(f"The model couldn't tell whether {count(search['unchecked'], 'passage')} fit the question. "
                      f"{'It was' if search['unchecked'] == 1 else 'They were'} used anyway.")
    if search["unranked"]:
        result.append(f"The reranker failed, so {brand} checked the passages in the order of the search. This answer may miss something. "
                      f"The administrator finds the reason in {brand}'s log.")
    elif search["fell_back"]:
        result.append(branded(FELL_BACK))
    return result


def summarized(passages: int, names: list[str]) -> str:
    """The useful passages are too long together, so the answer rests on notes about them."""
    files = names[0] if len(names) == 1 else f"{len(names)} files"
    return (f"The {passages:,} passages found in {files} are too long together for the model to take in at once. {brand} summarized what "
            f"they say about your question{'' if len(names) == 1 else ', file by file: ' + names_of(names, NAMES_IN_NOTICE)}. "
            "For exact wording, open the cited source.")


def shortened_again(names: list[str]) -> str:
    """The notes of all files together were too long, and a shorter version of them is used."""
    whose = (f"The summary of {names[0]} was still too large, so {brand} shortened it once more." if len(names) == 1 else
             f"The summaries of {len(names)} files were still too large, so {brand} shortened them once more.")
    return whose + " Small details may be missing. A narrower question gives more detail."
