"""What the page may do, for whom, and from where."""
import asyncio
import hashlib
import io
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio
from PIL import Image

from src.config import settings
from src.documents_page import links, routes
from src.ingestion.queue import IngestQueue, IngestStep
from src.main import create_app
from src.sources.storage import OriginalStore

pytestmark = pytest.mark.asyncio
SITE = "https://chat.example.com"
HOME = SITE + "/sauron/my-documents"
OWNER = ["network", "network-owners"]
READ = {"unit": "page", "pages": 2, "figures": 1, "pictures": [2], "tables": 0, "missing": [], "problems": [], "size": 9}


class Vectors:
    def __init__(self):
        self.deleted = []

    def delete_by_doc_id(self, doc_id):
        self.deleted.append(doc_id)


@pytest_asyncio.fixture
async def desk(store, tmp_path, monkeypatch):
    """The page behind a proxy that adds /sauron. Files are queued, but nothing reads them."""
    async def nothing(*args, **kwargs):
        pass
    queue, vectors = IngestQueue(), Vectors()
    monkeypatch.setattr(queue, "start_worker", nothing)
    monkeypatch.setattr(routes, "ingest_queue", queue)
    monkeypatch.setattr(routes, "get_metadata_store", lambda: store)
    monkeypatch.setattr(routes, "get_vector_store", lambda: vectors)
    monkeypatch.setattr(routes, "get_schema_registry", lambda: None)
    monkeypatch.setattr("src.ingestion.tabular_ingest.cleanup_spreadsheet_tables", nothing)
    monkeypatch.setattr("src.knowledge.graph_rag.reconcile_lightrag_with_metadata", nothing)
    monkeypatch.setattr(settings, "source_originals_dir", str(tmp_path / "originals"))
    monkeypatch.setattr(settings, "mcp_enabled", False)
    monkeypatch.setattr("src.ingestion.uploads.tempfile.tempdir", str(tmp_path))
    app = create_app()

    class Desk:
        pass
    desk = Desk()
    desk.store, desk.queue, desk.vectors, desk.folder = store, queue, vectors, tmp_path
    desk.guides = store.guides
    desk.lab = await store.add_dataset("Lab notes", "lab", default_acl_groups=["lab"])
    await store.change(desk.lab, managing_groups=["lab-owners"])

    async def file(doc_id="guide", name="Guide.pdf", dataset=None, groups=("network", "field"), **fields):
        content = f"content of {doc_id}".encode()
        path = tmp_path / doc_id
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        OriginalStore().retain(path, doc_id, digest, name)
        return await store.add_document(**{"doc_id": doc_id, "filename": name, "doc_type": name.rsplit(".", 1)[-1], "acl_groups": list(groups),
                                           "chunk_count": 1, "uploaded_by": "raj", "dataset_id": (dataset or desk.guides).id,
                                           "content_hash": digest, "own_groups": False, "reading": READ, "summary": "About routes."} | fields)
    desk.file = file

    def browser():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, root_path="/sauron"), base_url=HOME + "/", headers={"Origin": SITE})
    desk.browser = browser

    async def sign_in(*groups, name="ana@example.com"):
        client = browser()
        response = await client.post(await links.new_link(store, name, list(groups or OWNER)))
        assert response.status_code == 303 and response.headers["location"] == HOME + "/"
        return client
    desk.sign_in = sign_in
    desk.client = await sign_in()

    async def files(client=None):
        return (await (client or desk.client).get(f"api/datasets/{desk.guides.id}/files")).json()
    desk.files = files

    async def send(name="New.pdf", content=b"%PDF-1.7 new", client=None, dataset=None, **headers):
        return await (client or desk.client).post(f"api/datasets/{(dataset or desk.guides).id}/files",
                                                  files={"file": ("file", content, "application/pdf")},
                                                  headers={"X-File-Name": quote(name)} | {k.replace("_", "-"): v for k, v in headers.items()})
    desk.send = send
    return desk


# The link and the session

async def test_a_preview_does_not_use_up_the_link(desk):
    url, client = await links.new_link(desk.store, "ana", OWNER), desk.browser()
    page = await client.get(url)
    assert page.status_code == 200 and "Continue" in page.text and not client.cookies
    assert (await client.post(url)).status_code == 303
    again = await desk.browser().post(url)
    assert again.status_code == 410 and "my documents" in again.text and not again.cookies
    assert (await client.get(url)).status_code == 410


async def test_the_session_is_only_for_this_page_and_this_browser(desk):
    response = await desk.browser().post(await links.new_link(desk.store, "ana", OWNER))
    cookie = response.headers["set-cookie"].lower()
    for part in ("httponly", "secure", "samesite=strict", "path=/sauron/my-documents", "max-age=3600"):
        assert part in cookie
    assert "domain" not in cookie


async def test_another_site_cannot_open_a_session_here(desk):
    url = await links.new_link(desk.store, "ana", OWNER)
    for origin in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": ""}):
        assert (await desk.browser().post(url, headers=origin)).status_code == 403
    assert (await desk.browser().post(url)).status_code == 303


async def every_route(client, dataset, doc="guide"):
    """Each route that has data, with its answer."""
    base = f"api/datasets/{dataset}/files"
    for method, path in (("GET", "api/me"), ("GET", base), ("POST", base), ("POST", f"api/datasets/{dataset}/pieces/p"), ("GET", f"api/files/{doc}"),
                         ("GET", f"api/files/{doc}/pictures/p"), ("GET", f"api/files/{doc}/original"),
                         ("POST", f"api/files/{doc}/read-again"), ("POST", f"api/files/{doc}/delete"), ("POST", "api/uploads/u/remove")):
        yield method, path, await client.request(method, path, headers={"X-File-Name": "a.pdf"} if method == "POST" else {})


def all_routes(router=routes.router, before=""):
    """Newer versions of FastAPI keep a router inside another one as a branch of its own."""
    for route in router.routes:
        if hasattr(route, "original_router"):
            yield from all_routes(route.original_router, before + route.include_context.prefix)
        else:
            yield before + route.path, route.methods


async def test_this_list_has_every_route(desk):
    listed = {(m, re.sub(r"/(\d+|guide|p|u)(?=/|$)", "/{}", p)) for m, p, _ in [r async for r in every_route(desk.browser(), 1)]}
    known = {(m, re.sub(r"\{[^}]+\}", "{}", path).removeprefix("/my-documents/")) for path, methods in all_routes() for m in methods}
    assert {(m, p) for m, p in known if p.startswith("api/")} == listed


async def test_without_a_session_there_is_nothing(desk):
    await desk.file()
    async for method, path, response in every_route(desk.browser(), desk.guides.id):
        assert response.status_code == 401 and "my documents" in response.json()["detail"], path
    page = await desk.browser().get("")
    assert page.status_code == 401 and "my documents" in page.text
    assert await desk.store.get_document("guide")


async def test_security_filters_let_every_request_through(desk):
    """Filters in front of web sites commonly allow only GET and POST, and a body only as a form, in text or as JSON."""
    methods = {m for _, these in all_routes() for m in these}
    assert methods <= {"GET", "HEAD", "POST"}
    bare = await desk.client.post(f"api/datasets/{desk.guides.id}/files", content=b"%PDF-1.7", headers={"X-File-Name": "a.pdf"})
    assert bare.status_code == 400 and "Reload" in bare.json()["fix"]
    for form in ({"files": {"other": ("file", b"%PDF-1.7")}}, {"data": {"file": "text"}}, {"files": [("file", ("a", b"1")), ("file", ("b", b"2"))]},
                 {"content": b"--b", "headers": {"X-File-Name": "a.pdf", "Content-Type": "multipart/form-data"}}):
        odd = await desk.client.post(f"api/datasets/{desk.guides.id}/files", **{"headers": {"X-File-Name": "a.pdf"}} | form)
        assert odd.status_code == 400 and odd.json()["fix"], form
    assert await desk.store.list_uploads() == []


async def test_changes_from_other_sites_are_refused(desk):
    await desk.file()
    for origin in ("https://evil.example", "null", "", "https://chat.example.com.evil.example", "http://chat.example.com"):
        desk.client.headers["Origin"] = origin
        async for method, path, response in every_route(desk.client, desk.guides.id):
            assert method == "GET" or response.status_code == 403, (origin, path)
    del desk.client.headers["Origin"]
    assert (await desk.client.post("api/files/guide/delete")).status_code == 403
    assert await desk.store.get_document("guide") and await desk.store.list_uploads() == []


@pytest.mark.parametrize("missing", ["figure_public_base_url", "figure_link_signing_secret"])
async def test_the_page_is_off_until_it_is_set_up(desk, monkeypatch, missing):
    url = await links.new_link(desk.store, "ana", OWNER)
    monkeypatch.setattr(settings, missing, "")
    async for _, path, response in every_route(desk.client, desk.guides.id):
        assert response.status_code == 404, path
    for path in (url, "", "static/page.css"):
        assert (await desk.client.get(path)).status_code == 404


async def test_every_answer_is_private_and_runs_only_the_pages_own_code(desk):
    for response in [await desk.client.get(p) for p in ("", "static/page.js", "api/me", "api/files/none", "nothing/here")] + [
            await desk.browser().get("api/me")]:
        headers = response.headers
        assert headers["cache-control"] == "no-store" and headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "same-origin" and headers["x-frame-options"] == "DENY"
        policy = headers["content-security-policy"]
        assert "default-src 'none'" in policy and "script-src 'self'" in policy and "frame-ancestors 'none'" in policy
        assert "unsafe" not in policy and "http" not in policy


async def test_the_eye_is_served_with_the_page(desk):
    for name, kind in (("eye.svg", "image/svg+xml"), ("eye.png", "image/png")):
        reply = await desk.client.get(f"static/{name}")
        assert (reply.status_code, reply.headers["content-type"]) == (200, kind)


async def test_only_the_pages_own_files_are_served(desk):
    for path in ("static/../view.py", "static/%2e%2e/view.py", "static/nothing.js", "static/page.js.bak"):
        assert (await desk.client.get(path)).status_code in (401, 404), path


# Who may do what

@pytest.mark.parametrize("groups, allowed", [
    (["network", "network-owners"], True), (["field", "network-owners", "other"], True), (["ALL"], True),
    (["network"], False), (["network-owners"], False), (["lab", "lab-owners"], False), (["other"], False)])
async def test_only_managers_who_can_read_a_dataset_get_to_its_files(desk, groups, allowed):
    await desk.file()
    client = await desk.sign_in(*groups)
    names = [d["name"] for d in (await client.get("api/me")).json()["datasets"]]
    assert ("Network guides" in names) == allowed
    async for method, path, response in every_route(client, desk.guides.id):
        if path != "api/me":
            assert response.status_code < 400 or allowed or response.status_code == 404, path
            if not allowed:
                assert response.status_code == 404 and "Guide" not in response.text and "Network" not in response.text
    assert bool(await desk.store.get_document("guide")) != allowed


async def test_me_names_the_datasets_and_says_what_is_allowed(desk, monkeypatch):
    monkeypatch.setattr(settings, "documents_page_max_mb", 40)
    await desk.file()
    await desk.file("odd", "Odd.pdf", reading=READ | {"missing": [1], "problems": [{"why": "w", "fix": "f"}]})
    me = (await desk.client.get("api/me")).json()
    assert me["name"] == "ana@example.com" and 3500 < me["seconds"] <= 3600 and me["max_mb"] == 40 and not me["reader_missing"]
    assert me["datasets"] == [{"id": desk.guides.id, "name": "Network guides", "readers": ["network", "field"], "open": False, "files": 2, "attention": 1}]
    assert {".pdf", ".vsdx", ".docx", ".pptx", ".xlsx", ".csv", ".cfg"} <= set(me["types"]) and ".vsd" not in me["types"]
    outside = (await (await desk.sign_in("network-owners")).get("api/me")).json()
    assert outside["datasets"] == [] and outside["reader_missing"] and "Network" not in str(outside)


async def test_a_change_of_the_dataset_counts_at_once(desk):
    await desk.file()
    await desk.store.change(desk.guides, managing_groups=["others"])
    async for _, path, response in every_route(desk.client, desk.guides.id):
        assert path == "api/me" or response.status_code == 404
    await desk.store.change(desk.guides, managing_groups=["network-owners"], active=False)
    assert (await desk.client.post("api/files/guide/delete")).status_code == 404
    assert await desk.store.get_document("guide")


async def test_a_file_with_its_own_groups_stays_unknown_to_other_managers(desk):
    await desk.file("secret", "Secret.pdf", groups=["legal"], own_groups=True)
    assert await desk.files() == []
    async for _, path, response in every_route(desk.client, desk.guides.id, "secret"):
        assert "files/secret" not in path or response.status_code == 404
    legal = await desk.sign_in(*OWNER, "legal")
    [row] = await desk.files(legal)
    assert row["own_groups"] == ["legal"]


async def test_a_file_without_a_dataset_is_for_the_administrator(desk):
    await desk.file("loose", "Loose.pdf", dataset_id=0)
    assert (await desk.client.post("api/files/loose/delete")).status_code == 404


# Uploading

async def test_an_upload_waits_in_its_dataset_with_its_groups(desk):
    response = await desk.send("Überblick 100%.pdf", b"%PDF-1.7 made up")
    assert response.status_code == 201 and response.json()["name"] == "Überblick 100%.pdf"
    [row] = await desk.files()
    assert row == response.json() and (row["text"], row["by"], row["size"]) == ("Waiting to be read", "ana@example.com", 16)
    [job] = desk.queue.list_jobs()
    assert Path(job.file_path).read_bytes() == b"%PDF-1.7 made up" and job.file_path.endswith(".pdf")
    assert (job.acl_groups, job.inherited_groups, job.reader_groups) == (["network", "field"], ["network", "field"], OWNER)


@pytest.mark.parametrize("sent, name", [("../../etc/plan.pdf", "plan.pdf"), ("C:\\files\\plan.pdf", "plan.pdf"),
                                        ("a\r\nX: y.pdf", "aX: y.pdf"), ("<img src=x>.pdf", "<img src=x>.pdf"), (" plan.pdf ", "plan.pdf"),
                                        ("x" * 400 + ".pdf", "x" * 236 + ".pdf")])
async def test_names_are_only_names(desk, sent, name):
    assert (await desk.send(sent)).json()["name"] == name
    [job] = desk.queue.list_jobs()
    assert Path(job.file_path).parent == desk.folder and re.fullmatch(r"[\w-]+\.pdf", Path(job.file_path).name)


@pytest.mark.parametrize("name, status, why", [("old.vsd", 415, "older Visio"), ("program.exe", 415, "can't read .exe"), ("noend", 415, "can't read"),
                                               ("", 400, "name"), (".pdf", 400, "name")])
async def test_files_that_cannot_be_read_are_refused_with_what_to_do(desk, name, status, why):
    response = await desk.send(name)
    assert response.status_code == status and why in response.json()["detail"]
    assert status == 400 or response.json()["fix"]
    assert desk.queue.list_jobs() == [] and list(desk.folder.glob("tmp*")) == []


async def test_a_file_over_the_limit_is_refused_with_and_without_a_declared_size(desk, monkeypatch):
    monkeypatch.setattr(settings, "documents_page_max_mb", 1)
    big = b"x" * (1024 * 1024 + 1)

    arrived = []

    async def parts(content):
        body = b'--b\r\nContent-Disposition: form-data; name="file"; filename="file"\r\n\r\n' + content + b"\r\n--b--\r\n"
        for start in range(0, len(body), 65536):
            arrived.append(start)
            yield body[start:start + 65536]

    async def undeclared(content):
        return await desk.client.post(f"api/datasets/{desk.guides.id}/files", content=parts(content), headers={
            "X-File-Name": "New.pdf", "Content-Type": "multipart/form-data; boundary=b"})
    for response in (await desk.send(content=big), await desk.send(content=big * 2), await undeclared(big), await undeclared(big * 9)):
        assert response.status_code == 413 and "1 MB" in response.json()["detail"] and response.json()["fix"]
    assert max(arrived) < 2 * len(big), "it goes on reading a body that is far too large"
    assert list(desk.folder.glob("tmp*")) == []
    assert (await desk.send(content=big[:-1])).status_code == 201
    assert len(list(desk.folder.glob("tmp*"))) == 1


# Large files in pieces

BIG = bytes(range(256)) * 40


@pytest.fixture
def parts(desk):
    class Parts:
        async def piece(self, start, end, key="a1b2c3d4e5f6", client=None, at=None):
            return await (client or desk.client).post(f"api/datasets/{desk.guides.id}/pieces/{key}", files={"file": ("file", BIG[start:end])},
                                                      headers={"X-At": str(start if at is None else at)})

        async def whole(self, name="Big.pdf", key="a1b2c3d4e5f6", size=len(BIG), client=None, **headers):
            return await (client or desk.client).post(f"api/datasets/{desk.guides.id}/files", headers={
                "X-File-Name": quote(name), "X-Pieces": key, "X-Size": str(size)} | {k.replace("_", "-"): v for k, v in headers.items()})

        def kept(self):
            return [f for f in (desk.folder / "sauron-pieces").rglob("*") if f.is_file()]
    return Parts()


async def test_a_file_in_pieces_arrives_as_one(desk, parts):
    for start in range(0, len(BIG), 4000):
        got = await parts.piece(start, start + 4000)
        assert got.status_code == 200 and got.json() == {"have": min(start + 4000, len(BIG))}
    done = await parts.whole()
    assert done.status_code == 201 and done.json()["name"] == "Big.pdf" and done.json()["size"] == len(BIG)
    [job] = desk.queue.list_jobs()
    assert Path(job.file_path).read_bytes() == BIG and job.file_path.endswith(".pdf") and parts.kept() == []


async def test_a_piece_counts_once_and_a_gap_is_noticed(desk, parts):
    assert (await parts.piece(0, 4000)).json() == {"have": 4000}
    assert (await parts.piece(0, 4000)).json() == {"have": 4000}, "its answer was lost, so the page sent it again"
    assert (await parts.piece(8000, 10240)).json() == {"have": 4000}
    early = await parts.whole()
    assert early.status_code == 409 and early.json()["again"] and "same" not in early.json() and desk.queue.list_jobs() == []
    await parts.piece(4000, 10240)
    assert (await parts.whole()).status_code == 201


async def test_after_a_question_the_pieces_are_still_there(desk, parts):
    await desk.file(name="Big.pdf")
    await parts.piece(0, len(BIG))
    asked = await parts.whole()
    assert asked.status_code == 409 and asked.json()["same"]["id"] == "guide"
    kept = await parts.whole(X_If_Exists="keep")
    assert kept.status_code == 201 and kept.json()["name"] == "Big (2).pdf"
    assert Path(desk.queue.list_jobs()[0].file_path).read_bytes() == BIG


async def test_pieces_together_keep_to_the_limit(desk, parts, monkeypatch):
    monkeypatch.setattr(settings, "documents_page_max_mb", 1)
    for at in range(0, 1024 * 1024, 10240):
        last = await parts.piece(0, 10240, at=at)
    assert last.status_code == 413 and "1 MB" in last.json()["detail"] and parts.kept() == []


async def test_pieces_belong_to_the_person_who_sent_them(desk, parts):
    await parts.piece(0, len(BIG))
    other = await desk.sign_in(name="ben@example.com")
    assert (await parts.whole(client=other)).status_code == 409
    assert (await parts.piece(4000, 8000, client=other)).json() == {"have": 0}
    again = await desk.sign_in()
    assert (await parts.whole(client=again)).status_code == 201


async def test_unfinished_files_do_not_pile_up(desk, parts):
    await parts.piece(0, 100, key="oldoldoldold")
    [old] = parts.kept()
    os.utime(old, (time.time() - 3500,) * 2)
    other = await desk.sign_in(name="ben@example.com")
    await parts.piece(0, 100, client=other)
    assert old in parts.kept() and len(parts.kept()) == 2
    os.utime(old, (time.time() - 3700,) * 2)
    await parts.piece(0, 100, key="b2c3d4e5f6a1", client=other)
    assert old not in parts.kept() and len(parts.kept()) == 2, "nobody goes on with it"
    for file in parts.kept():
        file.unlink()
    for number in range(6):
        await parts.piece(0, 100, key=f"newnewnewnew{number}")
        for n, file in enumerate(sorted(parts.kept(), key=lambda f: f.stat().st_mtime_ns)):
            os.utime(file, (time.time() - 100 + n,) * 2)
    assert len(parts.kept()) == 3
    assert (await parts.piece(100, 200, key="newnewnewnew5")).json() == {"have": 200}


async def test_a_piece_needs_a_plain_key_and_place(desk, parts):
    for key in ("..%2F..%2Fx1234567", "short", "x" * 80, "a1b2c3d4 5f6"):
        assert (await parts.piece(0, 10, key=key)).status_code in (400, 404), key
    for at in ("-1", "", "x"):
        assert (await parts.piece(0, 10, at=at)).status_code == 400
    assert not (desk.folder / "sauron-pieces").exists()


async def test_an_empty_file_is_refused(desk):
    assert (await desk.send(content=b"")).status_code == 400
    assert list(desk.folder.glob("tmp*")) == []


async def test_a_name_that_is_there_needs_a_decision(desk):
    await desk.file(name="Plan.pdf")
    refused = await desk.send("plan.PDF")
    same = refused.json()["same"]
    assert refused.status_code == 409 and (same["id"], same["name"], same["by"]) == ("guide", "Plan.pdf", "raj")
    assert desk.queue.list_jobs() == []
    assert (await desk.send("Plan.pdf", X_If_Exists="keep")).json()["name"] == "Plan (2).pdf"
    assert (await desk.send("Plan.pdf", X_If_Exists="keep")).json()["name"] == "Plan (3).pdf"  # also counts files that wait
    assert (await desk.send("Plan (2).pdf")).status_code == 409


async def test_a_failed_upload_does_not_block_its_name_and_is_settled_by_the_next_try(desk):
    await desk.send("Plan.pdf")
    await desk.store.interrupt_uploads()
    desk.queue._jobs.clear()
    assert (await desk.send("Plan.pdf")).status_code == 201
    [row] = await desk.files()
    assert row["state"] == "waiting"


async def test_another_managers_hidden_file_of_that_name_is_not_given_away(desk):
    await desk.file(name="Plan.pdf", groups=["legal"], own_groups=True)
    assert (await desk.send("Plan.pdf")).status_code == 201


async def test_replacing_names_the_file_that_is_replaced(desk):
    await desk.file(name="Plan.pdf")
    row = (await desk.send("Plan 2027.pdf", X_Replaces="guide")).json()
    assert (row["name"], row["replaces"], row["text"]) == ("Plan 2027.pdf", "guide", "New version, waiting")
    [job] = desk.queue.list_jobs()
    assert (job.action, job.doc_id) == ("replace", "guide")
    assert (await desk.send("Plan 2028.pdf", X_Replaces="guide")).status_code == 409
    await desk.file("other", "Lab.pdf", desk.lab, groups=["lab"])
    for wrong in ("other", "nothing"):
        assert (await desk.send("x.pdf", X_Replaces=wrong)).status_code == 404
    assert len(desk.queue.list_jobs()) == 1 and len(list(desk.folder.glob("tmp*"))) == 1


async def test_a_file_is_only_replaced_in_its_own_dataset(desk):
    await desk.file("other", "Lab.pdf", desk.lab, groups=["lab"])
    both = await desk.sign_in(*OWNER, "lab", "lab-owners")
    assert (await desk.send("x.pdf", client=both, X_Replaces="other")).status_code == 404
    assert (await desk.send("x.pdf", client=both, dataset=desk.lab, X_Replaces="other")).status_code == 201


async def test_two_uploads_of_one_name_at_once_do_not_both_go_through(desk):
    answers = await asyncio.gather(*(desk.send("Same.pdf") for _ in range(4)))
    assert sorted(a.status_code for a in answers) == [201, 409, 409, 409]
    assert len(list(desk.folder.glob("tmp*"))) == 1


# The other actions

async def test_details_of_a_file(desk):
    await desk.file()
    await desk.store.add_activity("raj", "added", "guide", "Guide.pdf", desk.guides.id)
    await desk.store.add_activity("ana", "replaced", "guide", "Guide.pdf", desk.guides.id)
    await desk.store.put_figures("guide", [{"figure_id": f"p{n}", "page": n, "caption": f"Picture {n}", "assets": {}} for n in range(9)])
    found = (await desk.client.get("api/files/guide")).json()
    assert found["summary"] == "About routes." and found["id"] == "guide"
    assert [(h["text"], bool(h["at"])) for h in found["history"]] == [("Replaced by ana", True), ("Added by raj", True)]
    assert found["shots"] == []  # none of them has its image any more


async def test_history_of_a_file_from_before_it_was_kept(desk):
    await desk.file(uploaded_by="admin")
    assert [h["text"] for h in (await desk.client.get("api/files/guide")).json()["history"]] == ["Added by Administrator"]


async def test_pictures_and_the_original_come_only_to_managers(desk, monkeypatch, tmp_path):
    monkeypatch.setattr("src.figures.storage.FIGURE_ROOT", tmp_path / "figures")
    await desk.file()
    drawn = io.BytesIO()
    Image.new("RGB", (60, 40), "white").save(drawn, "PNG")
    raw, digest = drawn.getvalue(), hashlib.sha256(drawn.getvalue()).hexdigest()
    (tmp_path / "figures/guide").mkdir(parents=True)
    (tmp_path / f"figures/guide/{digest}.png").write_bytes(raw)
    record = {"figure_id": "p1", "page": 1, "caption": "Drawing", "kind": "diagram", "assets": {"preview": {
        "key": f"{digest}.png", "sha256": digest, "bytes": len(raw), "width": 60, "height": 40, "mime_type": "image/png"}}}
    await desk.store.put_figures("guide", [record])
    [shot] = (await desk.client.get("api/files/guide")).json()["shots"]
    assert (shot["id"], shot["caption"], shot["place"]) == ("p1", "Drawing", 2)
    picture = await desk.client.get("api/files/guide/pictures/p1")
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/png" and picture.content.startswith(b"\x89PNG")
    original = await desk.client.get("api/files/guide/original")
    assert original.content == b"content of guide"
    assert original.headers["content-disposition"] == "attachment; filename*=UTF-8''Guide.pdf"
    assert (await desk.client.get("api/files/guide/pictures/p2")).status_code == 404
    OriginalStore().delete_document("guide")
    assert (await desk.client.get("api/files/guide/original")).status_code == 404


async def test_reading_again_needs_the_original_and_nobody_elses_change(desk):
    await desk.file()
    row = (await desk.client.post("api/files/guide/read-again")).json()
    assert (row["id"], row["text"]) == ("guide", "Waiting to be read again")
    busy = await desk.client.post("api/files/guide/read-again")
    assert busy.status_code == 409 and "already" in busy.json()["detail"]
    await desk.file("bare", "Bare.pdf")
    OriginalStore().delete_document("bare")
    gone = await desk.client.post("api/files/bare/read-again")
    assert gone.status_code == 409 and "original" in gone.json()["detail"]
    assert [j.uploaded_by for j in desk.queue.list_jobs()] == ["ana@example.com"]


async def test_deleting_takes_back_a_new_version_that_waits(desk):
    await desk.file()
    await desk.send("Guide.pdf", X_Replaces="guide")
    assert (await desk.client.post("api/files/guide/delete")).status_code == 200
    assert await desk.files() == [] and desk.queue.list_jobs() == [] and list(desk.folder.glob("tmp*")) == []
    assert desk.vectors.deleted == ["guide"]
    [entry] = await desk.store.list_activity("guide")
    assert (entry.who, entry.action) == ("ana@example.com", "deleted")
    assert (await desk.client.post("api/files/guide/delete")).status_code == 404


async def test_deleting_says_if_something_is_left_in_the_graph(desk, monkeypatch):
    async def broken(*args):
        raise RuntimeError("no model")
    monkeypatch.setattr("src.knowledge.graph_rag.reconcile_lightrag_with_metadata", broken)
    await desk.file()
    response = await desk.client.post("api/files/guide/delete")
    assert response.status_code == 200 and "administrator" in response.json()["note"] and "no model" not in response.text


async def test_uploads_can_be_taken_back_while_they_wait_and_dismissed_when_they_failed(desk):
    row = (await desk.send()).json()
    upload = row["id"].removeprefix("upload-")
    [job] = desk.queue.list_jobs()
    job.taken, job.step = True, IngestStep.PARSING
    being_read = await desk.client.post(f"api/uploads/{upload}/remove")
    assert being_read.status_code == 409 and "being read" in being_read.json()["detail"]
    job.taken = False
    assert (await desk.client.post(f"api/uploads/{upload}/remove")).status_code == 200
    assert await desk.files() == []
    await desk.send()
    await desk.store.interrupt_uploads()
    [row] = await desk.files()
    stranger = await desk.sign_in("lab", "lab-owners")
    assert (await stranger.post(f"api/uploads/{row['id'][7:]}/remove")).status_code == 404
    assert (await desk.client.post(f"api/uploads/{row['id'][7:]}/remove")).status_code == 200
    assert await desk.files() == []


async def test_an_upload_with_its_own_groups_is_not_for_other_managers(desk):
    await desk.store.open_upload(job_id="theirs", action="add", filename="Secret.pdf", dataset_id=desk.guides.id, acl_groups=["legal"],
                                 follows=False, uploaded_by="raj", size=1)
    await desk.store.fail_upload("theirs", "why", "fix")
    assert await desk.files() == [] and (await desk.client.post("api/uploads/theirs/remove")).status_code == 404
    legal = await desk.sign_in(*OWNER, "legal")
    assert len(await desk.files(legal)) == 1 and (await legal.post("api/uploads/theirs/remove")).status_code == 200


async def test_the_address_without_its_last_slash_works_behind_the_proxy(desk):
    response = await desk.client.get(HOME)
    assert response.status_code == 307 and response.headers["location"] == HOME + "/"


async def test_an_open_dataset_says_so_before_an_upload(desk):
    """Its managers need no other group to read it, and its files are open from the start."""
    await desk.store.change(desk.guides, default_acl_groups=["network", "@everyone"])
    manager = await desk.sign_in("network-owners")
    guides, = (await manager.get("api/me")).json()["datasets"]
    assert (guides["readers"], guides["open"]) == (["network"], True)
    assert (await desk.send(client=manager)).status_code == 201
    assert next(iter(desk.queue.list_jobs())).acl_groups == ["network", "@everyone"]
    assert (await (await desk.sign_in("lab")).get("api/me")).json()["datasets"] == [], "Reading isn't managing"
    await desk.store.change(desk.guides, default_acl_groups=["network"])
    assert (await manager.get("api/me")).json()["datasets"] == []
