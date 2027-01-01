from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.admin import routes
from src.ingestion.queue import IngestQueue, IngestStep
from tests.panel import TOKEN


def test_admin_rebuild_auth_queue_progress_and_duplicate_guard(monkeypatch):
    q = IngestQueue()
    q.start_worker = AsyncMock()
    monkeypatch.setattr(routes, "get_vector_store", lambda: Mock())
    doc = SimpleNamespace(doc_id='d', filename='guide.pdf', acl_groups=['private'], dataset_id=5, chunk_count=300)
    monkeypatch.setattr(routes, 'ingest_queue', q)
    monkeypatch.setattr(routes, 'get_metadata_store', lambda: SimpleNamespace(list_documents=AsyncMock(return_value=[doc])))
    app = FastAPI(); app.include_router(routes.router)
    with TestClient(app) as client:
        assert client.post('/admin/api/knowledge-graph/rebuild').status_code == 401
        assert client.get('/admin/api/knowledge-graph/rebuild').status_code == 401
        client.cookies.set('sauron_session', TOKEN)
        assert client.post('/admin/api/knowledge-graph/rebuild', headers={'origin':'https://untrusted.example'}).status_code == 403
        response = client.post('/admin/api/knowledge-graph/rebuild')
        assert response.status_code == 200 and response.json()['queued'] == 1
        q.start_worker.assert_awaited_once()
        assert client.post('/admin/api/knowledge-graph/rebuild').status_code == 409
        status = client.get('/admin/api/knowledge-graph/rebuild').json()
        assert status['running'] and status['jobs'][0]['filename'] == 'guide.pdf'
        job = q.get_job(response.json()['job_ids'][0])
        q.fail_job(job.job_id, 'Model connection failed')
        status = client.get('/admin/api/knowledge-graph/rebuild').json()
        assert not status['running'] and status['jobs'][0]['error'] == 'Model connection failed'
        assert client.post('/admin/api/knowledge-graph/rebuild').status_code == 200
        status = client.get('/admin/api/knowledge-graph/rebuild').json()
        assert len(status['jobs']) == 1 and not status['jobs'][0]['error']


def test_rebuild_refuses_while_upload_is_active(monkeypatch):
    q = IngestQueue();q.enqueue('new.pdf', '/tmp/new.pdf', [], 'admin')
    monkeypatch.setattr(routes, 'ingest_queue', q)
    app=FastAPI();app.include_router(routes.router)
    with TestClient(app) as client:
        client.cookies.set('sauron_session', TOKEN)
        assert client.post('/admin/api/knowledge-graph/rebuild').status_code == 409


def test_admin_delete_reports_graph_failure(monkeypatch):
    store = SimpleNamespace(get_document=AsyncMock(return_value=None), delete_document=AsyncMock(), delete_entities_for_doc=AsyncMock(),
                            list_documents=AsyncMock(return_value=[SimpleNamespace(doc_id='keep')]))
    monkeypatch.setattr(routes, 'get_metadata_store', lambda: store)
    monkeypatch.setattr(routes, 'get_vector_store', lambda: SimpleNamespace(delete_by_doc_id=Mock()))
    monkeypatch.setattr(routes, 'get_schema_registry', lambda: Mock())
    monkeypatch.setattr('src.ingestion.tabular_ingest.cleanup_spreadsheet_tables', AsyncMock())
    cleanup=AsyncMock(side_effect=RuntimeError('delete failed'))
    monkeypatch.setattr('src.knowledge.graph_rag.reconcile_lightrag_with_metadata', cleanup)
    app=FastAPI();app.include_router(routes.router)
    with TestClient(app) as client:
        client.cookies.set('sauron_session', TOKEN)
        response=client.delete('/admin/api/documents/old')
        assert response.status_code == 503
        assert 'knowledge graph cleanup failed' in response.json()['detail']
        cleanup.assert_awaited_once_with({'keep'})


def test_rebuild_dispatches_without_a_prior_upload(monkeypatch):
    import time
    q = IngestQueue()
    doc = SimpleNamespace(doc_id='d', filename='guide.pdf', acl_groups=[], dataset_id=0, chunk_count=1)
    async def process(job, vectors, store):
        q.complete_job(job.job_id, job.doc_id, 1)
    q._process_job = AsyncMock(side_effect=process)
    monkeypatch.setattr(routes, 'ingest_queue', q)
    monkeypatch.setattr(routes, 'get_vector_store', lambda: Mock())
    monkeypatch.setattr(routes, 'get_metadata_store', lambda: SimpleNamespace(list_documents=AsyncMock(return_value=[doc])))
    app=FastAPI();app.include_router(routes.router)
    with TestClient(app) as client:
        client.cookies.set('sauron_session', TOKEN)
        assert client.post('/admin/api/knowledge-graph/rebuild').status_code == 200
        for _ in range(50):
            result=client.get('/admin/api/knowledge-graph/rebuild').json()
            if not result['running']: break
            time.sleep(.01)
        assert result['jobs'][0]['status'] == 'complete'
        q._process_job.assert_awaited_once()


GUIDE, AWARDS, GONE = (SimpleNamespace(doc_id=i, filename=f'{i}.pdf', acl_groups=[], dataset_id=0, chunk_count=3) for i in ('guide', 'awards', 'gone'))


def panel(monkeypatch, incomplete, page=None):
    q = IngestQueue()
    q.start_worker = AsyncMock()
    monkeypatch.setattr(routes, 'ingest_queue', q)
    monkeypatch.setattr(routes, 'get_vector_store', lambda: Mock())
    store = SimpleNamespace(list_documents=AsyncMock(return_value=[GUIDE, AWARDS]), list_datasets=AsyncMock(return_value=[]),
                            list_personas=AsyncMock(return_value=[]), list_merge_proposals=AsyncMock(return_value=[]))
    monkeypatch.setattr(routes, 'get_metadata_store', lambda: store)
    monkeypatch.setattr('src.knowledge.graph_rag.incomplete_documents', incomplete)
    monkeypatch.setattr('src.knowledge.graph_rag.load_graph_for_ui', AsyncMock(return_value=([], [])))
    app = FastAPI(); app.include_router(routes.router)
    client = TestClient(app); client.cookies.set('sauron_session', TOKEN)
    return client, q


LACKING = {'awards': {'missing': 2, 'parts': 6, 'reason': 'The list was <too> long'}, 'gone': {'missing': 1, 'parts': 1, 'reason': 'x'}}


def test_only_incomplete_documents_are_completed(monkeypatch):
    client, q = panel(monkeypatch, AsyncMock(return_value=LACKING))
    answer = client.post('/admin/api/knowledge-graph/rebuild?only=incomplete')
    assert answer.status_code == 200 and answer.json()['queued'] == 1
    assert [j.filename for j in q.list_jobs()] == ['awards.pdf']


def test_the_page_names_what_the_graph_lacks_and_why(monkeypatch):
    client, q = panel(monkeypatch, AsyncMock(return_value=LACKING))
    page = client.get('/admin/knowledge-graph').text
    assert 'awards.pdf' in page and '2 of 6 parts' in page and 'The list was &lt;too&gt; long' in page and 'id="kg-complete-button"' in page
    assert 'guide.pdf' not in page and 'gone.pdf' not in page
    q.enqueue_graph_rebuild(AWARDS)
    assert 'awards.pdf' not in client.get('/admin/knowledge-graph').text, 'it is being worked on'


def test_a_complete_graph_needs_no_button(monkeypatch):
    page = panel(monkeypatch, AsyncMock(return_value={}))[0].get('/admin/knowledge-graph').text
    assert 'kg-complete-button' not in page and 'kg-rebuild-button' in page


def test_an_unreadable_state_is_not_called_complete(monkeypatch):
    client, q = panel(monkeypatch, AsyncMock(side_effect=OSError('unreadable')))
    page = client.get('/admin/knowledge-graph')
    assert page.status_code == 200 and "can't be checked" in page.text
    answer = client.post('/admin/api/knowledge-graph/rebuild?only=incomplete')
    assert answer.status_code == 503 and "can't be checked" in answer.json()['detail'] and not q.list_jobs()
