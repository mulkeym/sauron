"""The files of a dataset as the page shows them: one row each, with its status in words."""
from __future__ import annotations

import re
from datetime import timezone

from src.datasets.access import reads, sees
from src.ingestion.queue import ALREADY, IngestStep
from src.ingestion.reading import WAITS, page_of

_PICTURES = re.compile(r"(?:Extracting figures|Describing drawings) \((\d+)/(\d+)\)")


def when(moment) -> str:
    if moment is None:
        return ""
    if moment.tzinfo is None:  # as SQLite returns it
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def who(name: str) -> str:
    return "Administrator" if name == "admin" else name or "Unknown"


def visible(dataset, docs, groups) -> list:
    """A file with its own groups is left out for managers who are in none of them."""
    return [d for d in docs if d.dataset_id == dataset.id and sees(d, groups)]


def visible_uploads(dataset, uploads, groups) -> list:
    return [u for u in uploads if u.dataset_id == dataset.id and (reads(dataset, groups) if u.follows else sees(u, groups))]


def _step(job) -> dict:
    """What Sauron is doing with a file now. ``job`` is None if its turn hasn't come."""
    if job is None or not job.taken:
        return {"state": "waiting", "text": "Waiting to be read"}
    if job.step == IngestStep.PARSING and job.progress == WAITS:
        return {"state": "waiting", "text": "Waiting to be read"}
    if job.step not in (IngestStep.QUEUED, IngestStep.PARSING):
        return {"state": "preparing", "text": "Preparing it for search"}
    if place := page_of(job.progress):
        return {"state": "reading", "text": "Reading page {} of {}".format(*place), "page": place[0], "total": place[1]}
    if found := _PICTURES.match(job.progress):
        done, total = int(found[1]), int(found[2])
        text = f"Looking at picture {min(done + 1, total)} of {total}"
    else:
        opening = job.step == IngestStep.QUEUED or not job.progress or job.progress.startswith("Parsing ")
        text = "Opening the file" if opening else "Reading tables and pictures"
    return {"state": "reading", "text": text}


def _of_upload(upload, job, replaces="") -> dict:
    row = {"id": f"upload-{upload.job_id}", "name": upload.filename, "known": False, "size": upload.size or None, "unit": "", "pages": 0,
           "figures": 0, "pictures": [], "tables": 0, "missing": [], "problems": [], "page": 0, "total": 0,
           "added": when(upload.created_at), "by": who(upload.uploaded_by), "own_groups": [], "actions": []}
    if upload.state != "open":
        return row | {"state": upload.state, "text": "Interrupted" if upload.state == "interrupted" else "Not added" if upload.why.startswith(ALREADY) else "Couldn't be read",
                      "problems": [{"why": upload.why, "fix": upload.fix}], "actions": ["dismiss"]}
    row |= _step(job)
    if job is None or not job.taken:
        row["actions"] = ["cancel"]
    if replaces:
        row |= {"replaces": replaces, "text": "New version, waiting" if row["state"] == "waiting"
                else "New version, " + row["text"][0].lower() + row["text"][1:]}
    return row


def _of_document(doc, changes, jobs, kept) -> dict:
    known = doc.reading or {}
    missing, problems = known.get("missing", []), list(known.get("problems", []))
    row = {"id": doc.doc_id, "name": doc.filename, "state": "ready", "text": "Ready", "known": doc.reading is not None,
           "size": known.get("size"), "unit": known.get("unit", ""), "pages": known.get("pages", 0), "figures": known.get("figures", 0),
           "pictures": known.get("pictures", []), "tables": known.get("tables", 0), "missing": missing, "problems": problems,
           "page": 0, "total": 0, "added": when(doc.created_at), "by": who(doc.uploaded_by),
           "own_groups": list(doc.acl_groups or []) if doc.own_groups else []}
    if missing:
        one = len(missing) == 1
        row |= {"state": "attention", "text": f"{len(missing)} {row['unit'] or 'page'}{'' if one else 's'} missing"}
    elif problems:
        row |= {"state": "attention", "text": "Read with gaps"}
    changing = False
    for change in changes:
        if change.state != "open":
            row["problems"] = [{"why": change.why, "fix": change.fix, "upload": change.job_id}, *row["problems"]]
            row |= {"state": "attention", "text": "Not replaced" if change.action == "replace"
                    else "Interrupted" if change.state == "interrupted" else "Couldn't be read again"}
    for change in changes:
        if change.state == "open":
            changing = True
            if change.action == "replace":
                row |= {"state": "ready", "text": "Ready, being replaced"}
            else:
                row |= _step(jobs.get(change.job_id))
                row["text"] = {"waiting": "Waiting to be read again"}.get(
                    row["state"], re.sub(r"^Reading page", "Reading again, page", row["text"]))
    row["actions"] = [action for action, possible in (
        ("replace", not changing), ("again", not changing and doc.doc_id in kept), ("download", doc.doc_id in kept), ("delete", True)) if possible]
    return row


def rows(dataset, docs, uploads, jobs, kept, groups) -> list[dict]:
    """``jobs`` are those in memory by their ID, ``kept`` the documents whose original is there."""
    docs = visible(dataset, docs, groups)
    here = {d.doc_id for d in docs}
    changes, own = {}, []
    for upload in visible_uploads(dataset, uploads, groups):
        job = jobs.get(upload.job_id)
        if job is not None and job.stored and job.doc_id in here:
            continue  # it is ready, and about to leave the list of uploads
        if upload.doc_id in here:
            changes.setdefault(upload.doc_id, []).append(upload)
            if upload.action != "replace" or upload.state != "open":
                continue
            own.append(_of_upload(upload, job, replaces=upload.doc_id))
        else:
            own.append(_of_upload(upload, job))
    return own + [_of_document(d, changes.get(d.doc_id, []), jobs, kept) for d in docs]
