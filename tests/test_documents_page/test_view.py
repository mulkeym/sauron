"""Every file has a status in words, during and after its upload."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.documents_page.view import rows
from src.ingestion.queue import IngestJob, IngestStep
from src.ingestion.reading import WAITS

SET = SimpleNamespace(id=1, name="Network guides", active=True, default_acl_groups=["network"], managing_groups=["owners"])
WHEN = datetime(2026, 12, 14, 9, 30, tzinfo=timezone.utc)
READ = {"unit": "page", "pages": 14, "figures": 3, "pictures": [2, 5], "tables": 1, "missing": [], "problems": [], "size": 5000}


def doc(doc_id="d", reading=READ, **fields):
    return SimpleNamespace(**{"doc_id": doc_id, "filename": "Guide.pdf", "doc_type": "pdf", "dataset_id": 1, "acl_groups": ["network"],
                              "own_groups": False, "uploaded_by": "ana", "created_at": WHEN, "reading": reading,
                              "content_hash": "0" * 64} | fields)


def upload(action="add", state="open", **fields):
    return SimpleNamespace(**{"job_id": "j", "action": action, "filename": "New.pdf", "doc_id": "" if action == "add" else "d",
                              "dataset_id": 1, "acl_groups": ["network"], "follows": True, "uploaded_by": "raj", "size": 900,
                              "state": state, "why": "", "fix": "", "created_at": WHEN} | fields)


def job(step=IngestStep.PARSING, progress="", taken=True, **fields):
    return IngestJob(job_id="j", filename="New.pdf", file_path="", acl_groups=["network"], uploaded_by="raj", step=step,
                     progress=progress, taken=taken, **fields)


def see(docs=(), uploads=(), jobs=(), groups=("network", "owners"), kept=("d",)):
    return rows(SET, list(docs), list(uploads), {j.job_id: j for j in jobs}, set(kept), list(groups))


def test_a_file_whose_turn_has_not_come_is_not_called_open():
    """One file is read at a time. The next ones have a worker already, but nobody has opened them."""
    [row] = see(uploads=[upload()], jobs=[job(progress=WAITS)])
    assert (row["state"], row["text"], row["actions"]) == ("waiting", "Waiting to be read", [])


def test_a_file_that_was_read_completely():
    [row] = see([doc()])
    assert row == {"id": "d", "name": "Guide.pdf", "state": "ready", "text": "Ready", "known": True, "size": 5000, "unit": "page",
                   "pages": 14, "figures": 3, "pictures": [2, 5], "tables": 1, "missing": [], "problems": [], "page": 0, "total": 0,
                   "added": "2026-12-14T09:30:00Z", "by": "ana", "own_groups": [],
                   "actions": ["replace", "again", "download", "delete"]}


@pytest.mark.parametrize("reading, text", [
    ({"missing": [7]}, "1 page missing"), ({"missing": [7, 19]}, "2 pages missing"),
    ({"unit": "slide", "missing": [1, 2]}, "2 slides missing"),
    ({"problems": [{"why": "2 pictures are only linked.", "fix": "Insert them."}]}, "Read with gaps")])
def test_a_file_with_gaps_needs_attention(reading, text):
    reading = READ | {"problems": [{"why": "w", "fix": "f"}]} | reading
    [row] = see([doc(reading=reading)])
    assert (row["state"], row["text"], row["problems"]) == ("attention", text, reading["problems"])


def test_a_file_read_before_this_was_kept_is_ready_with_nothing_known():
    [row] = see([doc(reading=None, uploaded_by="admin")])
    assert (row["state"], row["known"], row["size"], row["pages"], row["by"]) == ("ready", False, None, 0, "Administrator")


@pytest.mark.parametrize("work, state, text, page", [
    (None, "waiting", "Waiting to be read", (0, 0)),
    (job(IngestStep.QUEUED, taken=False), "waiting", "Waiting to be read", (0, 0)),
    (job(IngestStep.QUEUED), "reading", "Opening the file", (0, 0)),
    (job(progress="Parsing New.pdf"), "reading", "Opening the file", (0, 0)),
    (job(progress="Reading page 3 of 14"), "reading", "Reading page 3 of 14", (3, 14)),
    (job(progress="Extracting figures (0/9)…"), "reading", "Looking at picture 1 of 9", (0, 0)),
    (job(progress="Extracting figures (9/9)…"), "reading", "Looking at picture 9 of 9", (0, 0)),
    (job(progress="Describing drawings (2/8)"), "reading", "Looking at picture 3 of 8", (0, 0)),
    (job(progress="Reading spreadsheet tables"), "reading", "Reading tables and pictures", (0, 0)),
    (job(IngestStep.CATEGORIZING), "preparing", "Preparing it for search", (0, 0)),
    (job(IngestStep.EMBEDDING, "Embedding 40 fine chunks"), "preparing", "Preparing it for search", (0, 0))])
def test_an_upload_tells_how_far_it_is(work, state, text, page):
    [row] = see(uploads=[upload()], jobs=[work] if work else [])
    assert (row["id"], row["name"], row["state"], row["text"], (row["page"], row["total"])) == ("upload-j", "New.pdf", state, text, page)
    assert row["actions"] == (["cancel"] if state == "waiting" else []) and row["size"] == 900 and row["by"] == "raj"


@pytest.mark.parametrize("state, text", [("failed", "Couldn't be read"), ("interrupted", "Interrupted")])
def test_a_problem_stays_until_someone_deals_with_it(state, text):
    [row] = see(uploads=[upload(state=state, why="It broke.", fix="Do this.")])
    assert (row["state"], row["text"], row["actions"]) == (state, text, ["dismiss"])
    assert row["problems"] == [{"why": "It broke.", "fix": "Do this."}]


def test_a_file_that_is_there_already_is_not_called_unreadable():
    [row] = see(uploads=[upload(state="failed", why="This file is already here, as Guide.pdf.", fix="f")])
    assert (row["state"], row["text"], row["actions"]) == ("failed", "Not added", ["dismiss"])


def test_a_new_version_has_its_own_row_and_the_old_one_says_so():
    new, old = see([doc()], [upload("replace")])
    assert (new["text"], new["actions"], new["replaces"]) == ("New version, waiting", ["cancel"], "d")
    assert (old["state"], old["text"], old["actions"]) == ("ready", "Ready, being replaced", ["download", "delete"])
    new, _ = see([doc()], [upload("replace")], [job(progress="Reading page 3 of 14")])
    assert (new["text"], new["page"]) == ("New version, reading page 3 of 14", 3)


def test_reading_again_shows_on_the_files_own_row():
    [row] = see([doc()], [upload("read again")])
    assert (row["id"], row["state"], row["text"], row["actions"]) == ("d", "waiting", "Waiting to be read again", ["download", "delete"])
    [row] = see([doc()], [upload("read again")], [job(progress="Reading page 3 of 14")])
    assert (row["state"], row["text"], row["page"], row["total"], row["pages"]) == ("reading", "Reading again, page 3 of 14", 3, 14, 14)
    [row] = see([doc()], [upload("read again")], [job(IngestStep.EMBEDDING)])
    assert (row["state"], row["text"]) == ("preparing", "Preparing it for search")


@pytest.mark.parametrize("action, state, text", [
    ("read again", "failed", "Couldn't be read again"), ("read again", "interrupted", "Interrupted"),
    ("replace", "failed", "Not replaced"), ("replace", "interrupted", "Not replaced")])
def test_a_change_that_failed_is_told_on_the_file_which_is_still_used(action, state, text):
    [row] = see([doc()], [upload(action, state, why="w", fix="f")])
    assert (row["id"], row["state"], row["text"]) == ("d", "attention", text)
    assert row["problems"] == [{"why": "w", "fix": "f", "upload": "j"}] and row["actions"] == ["replace", "again", "download", "delete"]
    [row] = see([], [upload(action, state, why="w", fix="f")])  # the file was deleted
    assert (row["id"], row["actions"]) == ("upload-j", ["dismiss"])


def test_a_file_is_not_shown_twice_in_the_moment_it_gets_ready():
    [row] = see([doc()], [upload()], [job(IngestStep.EXTRACTING_ENTITIES, stored=True, doc_id="d")])
    assert (row["id"], row["state"]) == ("d", "ready")


def test_without_its_original_a_file_cannot_be_read_again_or_downloaded():
    [row] = see([doc()], kept=[])
    assert row["actions"] == ["replace", "delete"]


def test_files_with_own_groups_are_shown_only_to_those_in_them():
    own = doc(acl_groups=["legal"], own_groups=True)
    waiting = upload(acl_groups=["legal"], follows=False)
    change = upload("read again", job_id="k", acl_groups=["legal"], follows=False)
    assert see([own], [waiting, change]) == []
    assert len(see([own], [waiting, change], groups=["network", "owners", "legal"])) == 2
    [row] = see([own], groups=["network", "owners", "legal"])
    assert row["own_groups"] == ["legal"]


def test_an_open_upload_follows_its_dataset_like_the_file_will():
    assert len(see(uploads=[upload(acl_groups=["before"], follows=True)])) == 1


def test_only_files_of_this_dataset():
    assert see([doc(dataset_id=2)], [upload(dataset_id=2)]) == []
