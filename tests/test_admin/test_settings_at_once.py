"""What is saved in the control panel counts at once. Nobody needs access to the server for that."""
import re
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.admin import settings_catalog as catalog
from src.api.query_jobs import query_queue
from src.config import Settings, settings
from src.ingestion.queue import ingest_queue
from src.retrieval import index_model, index_opening
from tests.test_admin.test_answer_settings import client, login  # noqa: F401 (client is a fixture)
from tests.test_admin.test_model_settings import admin, save, saved, server  # noqa: F401 (fixtures)
from tests.test_admin.test_overview import seen

PAGES = ("security", "models", "retrieval", "system", "answers", "advanced", "my-documents")  # a restored backup still needs one


@pytest.fixture
def parts(admin, monkeypatch):  # noqa: F811
    """What has to hear of changes."""
    from src.knowledge import graph_rag
    it = SimpleNamespace(files=MagicMock(), questions=MagicMock(), graph=AsyncMock(), index=MagicMock(return_value=False),
                         agents=SimpleNamespace(fit=AsyncMock(), taken=lambda path: path == "/admin/login"))
    monkeypatch.setattr(ingest_queue, "fit", it.files)
    monkeypatch.setattr(query_queue, "fit", it.questions)
    monkeypatch.setattr(graph_rag, "fit", it.graph)
    monkeypatch.setattr(index_opening, "change", it.index)
    admin.app.state.agents = it.agents
    return it


def test_more_calls_at_once_count_from_the_next_question(admin):  # noqa: F811
    answer = save(admin, vllm_model_name="another-model", llm_concurrency="8")
    assert answer.status_code == 200 and "Changes are active" in answer.text and "estart" not in answer.text
    assert settings.llm_concurrency == 8 and settings.vllm_model_name == "another-model"


def test_every_part_hears_of_a_change(admin, parts):  # noqa: F811
    save(admin, max_parallel_ingestion="5")
    for part in (parts.files, parts.questions, parts.graph, parts.index, parts.agents.fit):
        assert part.call_count == 1


def test_no_setting_waits_for_a_restart(admin):  # noqa: F811
    """Each one that can be changed is in force after saving. Only the embedding model takes over by itself a moment later."""
    left = []
    for name, info in Settings.model_fields.items():
        before = getattr(settings, name)
        if name in catalog.EMBEDDING_FIELDS | catalog.PLACES | catalog.MEASURED | {"require_own_sign_in", "emergency_account"}:
            continue
        if info.annotation is bool:
            new = str(not before).lower()
        elif info.annotation in (int, float):
            new = str(before + 1)
        else:
            continue
        answer = save(admin, **{name: new})
        if answer.status_code == 200 and str(getattr(settings, name)).lower() != new:
            left.append(name)
        setattr(settings, name, before)
        catalog.SETTINGS_PATH.unlink(missing_ok=True)
    assert not left


@pytest.mark.parametrize("page", PAGES)
def test_no_page_asks_for_a_restart(admin, page, monkeypatch):  # noqa: F811
    from src.admin import routes
    monkeypatch.setattr(routes, "get_metadata_store", lambda: AsyncMock())
    text = admin.get(f"/admin/settings/{page}").text
    assert not re.search(r"needs a restart|restart sauron|sauron is restarted", text, re.I)


# --- Where the data is ------------------------------------------------------

def test_the_places_of_the_data_are_shown_and_stay_as_they_are(admin):  # noqa: F811
    before = {name: getattr(settings, name) for name in catalog.PLACES}
    answer = save(admin, lancedb_path="/elsewhere", database_url="sqlite+aiosqlite:///elsewhere.db")
    assert answer.status_code == 200
    assert {name: getattr(settings, name) for name in catalog.PLACES} == before and not catalog.PLACES & saved().keys()
    page = admin.get("/admin/settings/advanced").text
    assert settings.lancedb_path in page and 'name="lancedb_path"' not in page
    assert settings.database_url not in page  # it can hold a password
    assert "Decided where Sauron is installed" in seen(page)


# --- The interface for agents -----------------------------------------------

@pytest.mark.parametrize("path", ["mcp", "/", "", "/a b", "/{x}", "/mcp/"])
def test_an_impossible_path_for_agents_is_refused(admin, parts, path):  # noqa: F811
    answer = save(admin, mcp_path=path)
    assert answer.status_code == 422 and "/mcp" in answer.text and settings.mcp_path == "/mcp"


def test_a_path_that_sauron_uses_itself_is_refused(admin, parts):  # noqa: F811
    answer = save(admin, mcp_path="/admin/login")
    assert answer.status_code == 422 and "itself" in answer.text and settings.mcp_path == "/mcp" and not parts.agents.fit.called


def test_the_page_system_switches_the_interface_for_agents(admin, parts):  # noqa: F811
    page = admin.get("/admin/settings/system").text
    assert 'name="mcp_enabled"' in page and 'name="mcp_path"' in page
    save(admin, mcp_enabled="false", mcp_path="/agents")
    assert settings.mcp_enabled is False and settings.mcp_path == "/agents" and parts.agents.fit.await_count == 1


# --- The embedding model ----------------------------------------------------

def test_another_embedding_model_is_tried_and_then_takes_over_by_itself(admin, parts, server):  # noqa: F811
    parts.index.return_value = True
    answer = save(admin, embedding_mode="api", embedding_api_url="http://vectors/v1", embedding_model_name="big")
    assert answer.status_code == 200 and "estart" not in answer.text
    assert "changing to the embedding model big" in seen(answer.text) and "No document has to be uploaded again" in seen(answer.text)
    assert server[0][0] == "http://vectors/v1/embeddings" and server[0][1]["model"] == "big"
    assert saved()["embedding_model_name"] == "big" and settings.embedding_mode == "local", "the change itself does that"


def test_a_service_that_does_not_answer_is_not_saved(admin, parts):  # noqa: F811
    answer = save(admin, embedding_mode="api", embedding_api_url="http://127.0.0.1:9/v1", embedding_model_name="big", llm_concurrency="7")
    assert answer.status_code == 422 and unescape(seen(answer.text)) == "Not saved. The embedding model big doesn't work: http://127.0.0.1:9/v1 can't be reached."
    assert not catalog.SETTINGS_PATH.exists() and settings.llm_concurrency != 7 and not parts.index.called


def test_the_service_is_not_asked_when_something_else_is_saved(admin, parts, server, monkeypatch):  # noqa: F811
    for name, value in {"embedding_mode": "api", "embedding_api_url": "http://vectors/v1", "embedding_model_name": "big"}.items():
        monkeypatch.setattr(settings, name, value)
    save(admin, embedding_mode="api", embedding_api_url="http://vectors/v1", embedding_model_name="big", llm_concurrency="3")
    assert not server and settings.llm_concurrency == 3


def test_the_page_says_what_the_change_waits_for(admin, monkeypatch):  # noqa: F811
    def told():
        return seen(admin.get("/admin/api/settings/index-status").text)
    save_as = {"embedding_model_name": "big"}
    catalog.persist_settings(catalog.configured_values() | save_as)
    with index_model.used_by("files"), index_model.used_by("files"):
        index_model.wait_for("files")
        assert "big" in told() and "2 files" in told() and "earlier model" in told()
    with index_model.used_by("questions"):
        index_model.wait_for("questions")
        assert "1 question" in told()
    index_model.starting()
    assert "checking" in told()


# --- The built-in reranker --------------------------------------------------

def test_another_built_in_reranker_is_loaded_when_it_is_needed(monkeypatch):
    from src.retrieval.vector_store import VectorStore
    loaded = []
    monkeypatch.setitem(__import__("sys").modules, "sentence_transformers", SimpleNamespace(CrossEncoder=lambda name, **k: loaded.append(name) or name))
    monkeypatch.setattr(VectorStore, "_cross_encoder_model", None)
    monkeypatch.setattr(VectorStore, "_cross_encoder_name", "")
    monkeypatch.setattr(settings, "rerank_model", "one")
    assert VectorStore._get_cross_encoder_model() == VectorStore._get_cross_encoder_model() == "one"
    monkeypatch.setattr(settings, "rerank_model", "two")
    assert VectorStore._get_cross_encoder_model() == "two" and loaded == ["one", "two"]


# --- All of it together, in the real application -----------------------------

@pytest.mark.asyncio
async def test_the_running_application_follows(admin, monkeypatch, tmp_path):  # noqa: F811
    import httpx
    from src import main
    from src.api import routes_ingest
    from src.db.metadata import MetadataStore
    from tests.test_mcp.test_http import _headers, _request
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/m.db")
    monkeypatch.setattr(routes_ingest, "_metadata_store", store)
    monkeypatch.setattr(index_opening, "open_index", AsyncMock())
    app = main.create_app()
    async with main.lifespan(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver") as c:
        login(c)

        async def ask(path):
            return (await c.post(path, json=_request("tools/list"), headers=_headers())).status_code

        async def choose(**values):
            return await c.post("/admin/api/settings", data=values, headers={"Origin": "http://testserver"})
        assert await ask("/mcp") == 200
        assert (await choose(mcp_path="/agents")).status_code == 200
        assert (await ask("/mcp"), await ask("/agents")) == (404, 200)
        assert "itself" in (await choose(mcp_path="/api/health")).text
        await choose(mcp_enabled="false")
        assert await ask("/agents") == 404
    await store.engine.dispose()
