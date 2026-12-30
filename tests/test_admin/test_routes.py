import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from fastapi.testclient import TestClient

@pytest.fixture
def client():
    from src.admin.routes import _create_session, _active_sessions
    from src.main import create_app
    token = _create_session()
    client = TestClient(create_app(), cookies={"sauron_session": token})
    yield client
    _active_sessions.discard(token)

def test_documents_page(client):
    with patch("src.admin.routes.get_metadata_store") as mock_get:
        store = AsyncMock()
        doc = MagicMock()
        doc.doc_id = "d1"
        doc.filename = "test.pdf"
        doc.doc_type = "pdf"
        doc.category = "finance"
        doc.acl_groups = ["finance"]
        doc.chunk_count = 5
        doc.uploaded_by = "mike"
        store.list_documents.return_value = [doc]
        mock_get.return_value = store
        resp = client.get("/admin/documents")
    assert resp.status_code == 200
    assert "test.pdf" in resp.text

def test_proposals_page(client):
    with patch("src.admin.routes.get_metadata_store") as mock_get:
        store = AsyncMock()
        proposal = MagicMock()
        proposal.id = 1
        proposal.proposed_name = "legal"
        proposal.proposed_description = "Legal docs"
        proposal.proposed_acl_groups = ["legal"]
        proposal.proposed_keywords = ["contract"]
        proposal.proposed_by = "system"
        store.list_proposals.return_value = [proposal]
        mock_get.return_value = store
        resp = client.get("/admin/proposals")
    assert resp.status_code == 200
    assert "legal" in resp.text

def test_approve_proposal(client):
    with patch("src.admin.routes.get_metadata_store") as mock_get:
        store = AsyncMock()
        store.approve_proposal = AsyncMock()
        mock_get.return_value = store
        resp = client.post("/admin/api/proposals/1/approve")
    assert resp.status_code == 200
    store.approve_proposal.assert_called_once()

def test_reject_proposal(client):
    with patch("src.admin.routes.get_metadata_store") as mock_get:
        store = AsyncMock()
        store.reject_proposal = AsyncMock()
        mock_get.return_value = store
        resp = client.post("/admin/api/proposals/1/reject")
    assert resp.status_code == 200
    store.reject_proposal.assert_called_once()

def test_knowledge_graph_filtered_by_app(client):
    """Filtering by app_id returns only entities from that app's documents."""
    with patch("src.admin.routes.get_metadata_store") as mock_get:
        store = AsyncMock()
        store.list_applications.return_value = []
        mock_get.return_value = store

        with patch("src.knowledge.graph_rag.load_graph_for_ui") as mock_graph:
            mock_graph.return_value = (
                [{"name": "Acme Corp", "type": "organization"}, {"name": "Bob Smith", "type": "person"}],
                [{"source": "Acme Corp", "target": "Bob Smith", "label": "employs"}],
            )
            with patch("src.knowledge.graph_rag._get_dataset_allowed_entities") as mock_app_filter:
                mock_app_filter.return_value = {"Acme Corp"}
                resp = client.get("/admin/api/knowledge-graph/filtered?app_id=1")

    assert resp.status_code == 200
    data = resp.json()
    assert len(data["entities"]) == 1
    assert data["entities"][0]["name"] == "Acme Corp"
    assert len(data["relationships"]) == 0  # Bob filtered out, so edge is removed


def test_knowledge_graph_filtered_by_app_and_persona(client):
    """When both app_id and groups are set, result is the intersection."""
    with patch("src.admin.routes.get_metadata_store") as mock_get:
        store = AsyncMock()
        mock_get.return_value = store

        with patch("src.knowledge.graph_rag.load_graph_for_ui") as mock_graph:
            mock_graph.return_value = (
                [
                    {"name": "Acme Corp", "type": "organization"},
                    {"name": "Bob Smith", "type": "person"},
                    {"name": "Secret Project", "type": "concept"},
                ],
                [],
            )
            with patch("src.knowledge.graph_rag._get_dataset_allowed_entities") as mock_app:
                mock_app.return_value = {"Acme Corp", "Bob Smith"}  # app has these two
                with patch("src.knowledge.graph_rag._get_acl_allowed_entities") as mock_acl:
                    mock_acl.return_value = {"Acme Corp", "Secret Project"}  # persona sees these two
                    resp = client.get("/admin/api/knowledge-graph/filtered?app_id=1&groups=finance")

    assert resp.status_code == 200
    data = resp.json()
    # Intersection: only "Acme Corp" is in both sets
    assert len(data["entities"]) == 1
    assert data["entities"][0]["name"] == "Acme Corp"


@pytest.mark.parametrize('answer', ['hi', '## Steps\n\n<img src=x onerror="alert(1)">'])
def test_playground_query_records_activity(client, answer):
    from src.generation.rag_chain import RAGResponse
    from src.agent.graph import AgentTrace
    rec = AsyncMock()
    result = RAGResponse(answer=answer, citations=[], query_type="lookup")
    trace = AgentTrace(query_type="lookup", total_time=1.2)
    store = AsyncMock()
    store.resolve_play_user_groups.return_value = ["finance"]
    with patch("src.admin.routes._is_authenticated", return_value=True), \
         patch("src.admin.routes.get_metadata_store", return_value=store), \
         patch("src.admin.routes.get_vector_store", return_value=MagicMock()), \
         patch("src.admin.routes.get_schema_registry", return_value=MagicMock()), \
         patch("src.agent.graph.run_agent_with_trace", new_callable=AsyncMock, return_value=(result, trace)), \
         patch("src.audit.activity.record_query_activity", rec):
        resp = client.post(
            "/admin/api/playground/query",
            data={"question": "What is PTO?", "play_user": "mike"},
        )
    assert resp.status_code == 200
    import html
    assert answer in html.unescape(resp.text) and "<img src=x" not in resp.text
    assert '<img' not in resp.text
    rec.assert_awaited()
    kwargs = rec.await_args.kwargs
    assert kwargs["source"] == "playground"
    assert kwargs["tool"] == "playground"
    assert kwargs["username"] == "mike"
    assert kwargs["user_groups"] == ["finance"]
    assert kwargs["query_text"] == "What is PTO?"
    assert kwargs["strategy"] == "lookup"
    assert kwargs["status"] == "ok"
