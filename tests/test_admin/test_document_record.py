"""Administrators see who changed which file, and which uploads a restart broke off."""
import pytest

from tests.test_admin.test_dataset_access import library  # noqa: F401
from tests.test_admin.test_dataset_page import page, words  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_the_audit_page_lists_changes_to_files(page, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr("src.config.settings.audit_log_path", str(tmp_path / "none.jsonl"))
    await page.store.add_activity("ana", "added", "x", "Guide <b>.pdf", page.dataset.id)
    await page.store.add_activity("raj", "deleted", "y", "Plan.vsdx", 0)
    html = (await page.client.get("/admin/audit")).text
    text = words(html)
    assert "Plan.vsdx" in text and text.index("Plan.vsdx") < text.index("Guide")  # the latest first
    assert "raj" in text and "Deleted" in text and "WAN" in text and "Guide &lt;b&gt;.pdf" in html


async def test_the_list_of_documents_names_and_sorts_their_types(page):  # noqa: F811
    import re
    html = (await page.client.get("/admin/documents")).text
    names = [words(name) for name in re.findall(r"<th[ >].*?</th>|<th>.*?</th>", html, re.S)]
    row = re.search(r"<tr>\s*<td><input type=\"checkbox\" class=\"doc-select\".*?</tr>", html, re.S)[0]
    cells = re.findall(r"<td.*?</td>", row, re.S)
    assert len(names) == len(cells) and 'data-sorts="%d"' % names.index("Type") in html
    [doc] = [d for d in await page.store.list_documents() if d.filename == words(cells[names.index("Name")])]
    assert words(cells[names.index("Type")]) == doc.doc_type


async def test_old_records_of_agents_are_still_shown(page, tmp_path, monkeypatch):  # noqa: F811
    from src.audit.logger import AuditEntry, AuditLogger
    log = tmp_path / "audit.jsonl"
    monkeypatch.setattr("src.config.settings.audit_log_path", str(log))
    empty = words((await page.client.get("/admin/audit")).text)
    assert "No agent has asked" not in empty, "newer questions are under Questions"
    AuditLogger(str(log)).log(AuditEntry(agent_id="planner", tool="ask", query="Which hub?", timestamp=1767225600.0))
    with log.open("a") as more:
        more.write('{"agent_id": "older", "timestamp": "2025-12-31T08:00:00+00:00", "query": "Which VLAN?"}\n')
    answer = await page.client.get("/admin/audit")
    assert answer.status_code == 200 and "2026-01-01 00:00 UTC" in answer.text and "2025-12-31 08:00 UTC" in answer.text
    assert "planner" in answer.text


async def test_the_queue_page_names_uploads_that_were_broken_off(page):  # noqa: F811
    await page.store.open_upload(job_id="j1", filename="Plan.pdf", dataset_id=page.dataset.id, acl_groups=["ops"], follows=True,
                                 uploaded_by="ana", size=5, action="add")
    assert "Plan.pdf" not in (await page.client.get("/admin/queue")).text
    await page.store.interrupt_uploads()
    text = words((await page.client.get("/admin/queue")).text)
    assert "Plan.pdf" in text and "Upload it again." in text and "ana" in text
    assert (await page.client.delete("/admin/api/uploads/j1")).status_code == 200
    assert "Plan.pdf" not in (await page.client.get("/admin/queue")).text


async def test_deleting_in_the_admin_site_is_recorded(page, monkeypatch):  # noqa: F811
    async def nothing(*args, **kwargs):
        pass
    monkeypatch.setattr("src.knowledge.graph_rag.reconcile_lightrag_with_metadata", nothing)
    assert (await page.client.delete("/admin/api/documents/a-1")).status_code == 200
    [entry] = await page.store.list_activity("a-1")
    assert (entry.who, entry.action, entry.filename) == ("admin", "deleted", "a-1.pdf")
