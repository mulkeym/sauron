import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.admin import routes
from src.admin import settings_catalog as catalog
from src.config import settings, Settings, _load_persisted_settings
from tests.panel import TOKEN


@pytest.fixture
def client(monkeypatch, tmp_path):
    original = settings.model_dump()
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "settings.json")
    app = FastAPI()
    app.include_router(routes.router)
    c = TestClient(app)
    yield c
    for k, v in original.items():
        setattr(settings, k, v)


def login(client):
    client.cookies.set("sauron_session", TOKEN)


def test_admin_api_rejects_unauthenticated_read_and_write(client, monkeypatch):
    called = AsyncMock()
    monkeypatch.setattr(routes, "get_metadata_store", lambda: called)
    assert client.post("/admin/api/settings", data={"query_cache_mode": "semantic"}).status_code == 401
    assert client.get("/admin/api/settings/cache-stats").status_code == 401
    assert not catalog.SETTINGS_PATH.exists()
    assert client.post("/admin/api/proposals/1/approve").status_code == 401
    called.approve_proposal.assert_not_called()


def test_admin_api_rejects_cross_origin(client):
    login(client)
    response = client.post("/admin/api/settings", data={"query_cache_mode": "exact"}, headers={"Origin": "https://untrusted.test"})
    assert response.status_code == 403
    assert not catalog.SETTINGS_PATH.exists()


def test_all_settings_render_labeled_controls_without_secrets(client):
    login(client)
    settings.mcp_openwebui_jwt_secret = "do-not-display-this-value"
    response = client.get("/admin/settings/advanced")
    assert response.status_code == 200
    assert "do-not-display-this-value" not in response.text
    for name in set(Settings.model_fields) - catalog.MEASURED:
        assert f'name="{name}"' in response.text, name
        assert f'for="{name}"' in response.text, name


def test_valid_settings_persist_and_survive_reload(client, tmp_path, monkeypatch):
    login(client)
    response = client.post("/admin/api/settings", data={
        "query_cache_mode": "exact", "query_cache_ttl_seconds": "900",
        "answer_domain_instructions": "Ask which firmware applies.",
    })
    assert response.status_code == 200
    assert settings.query_cache_mode == "exact"
    saved = json.loads(catalog.SETTINGS_PATH.read_text())
    assert saved["query_cache_ttl_seconds"] == 900
    assert saved["answer_domain_instructions"] == "Ask which firmware applies."
    assert catalog.SETTINGS_PATH.stat().st_mode & 0o077 == 0
    from src.agent.synthesizer import get_system_prompt
    assert "Ask which firmware applies." in get_system_prompt()
    assert "Ask which firmware applies." in client.get("/admin/settings/answers").text
    (tmp_path / "data").mkdir()
    (tmp_path / "data/settings.json").write_text(json.dumps(saved))
    monkeypatch.chdir(tmp_path)
    loaded = _load_persisted_settings(Settings(_env_file=None))
    assert loaded.query_cache_mode == "exact"
    assert loaded.answer_domain_instructions == "Ask which firmware applies."


def test_invalid_partial_update_changes_nothing(client):
    login(client)
    before = settings.model_dump()
    response = client.post("/admin/api/settings", data={"answer_domain_instructions": "Must not apply", "query_cache_ttl_seconds": "-5"})
    assert response.status_code == 422
    assert settings.model_dump() == before
    assert not catalog.SETTINGS_PATH.exists()


def test_restart_fields_are_saved_without_switching_live_datastores(client):
    login(client)
    old = settings.lancedb_path
    response = client.post("/admin/api/settings", data={"lancedb_path": "/new/data/location"})
    assert response.status_code == 200 and "Restart" in response.text
    assert settings.lancedb_path == old
    assert json.loads(catalog.SETTINGS_PATH.read_text())["lancedb_path"] == "/new/data/location"
    response = client.get("/admin/settings/advanced")
    assert "change pending" in response.text and "/new/data/location" in response.text
    client.post("/admin/api/settings", data={"query_cache_mode": "off"})
    assert json.loads(catalog.SETTINGS_PATH.read_text())["lancedb_path"] == "/new/data/location"


def test_blank_secrets_preserve_existing_values(client):
    login(client)
    settings.mcp_openwebui_jwt_secret = "existing-value"
    client.post("/admin/api/settings", data={"keep_blank_secrets": "true", "mcp_openwebui_jwt_secret": ""})
    assert settings.mcp_openwebui_jwt_secret == "existing-value"


def test_trusted_header_settings_save_apply_and_reload(client, tmp_path, monkeypatch):
    from src.mcp.auth import extract_mcp_context, MCPAuthenticationError

    login(client)
    settings.mcp_openwebui_jwt_secret = ""
    headers = {"X-API-Key": "test-key-1", "X-Team-User": "alice", "X-Team-Groups": "team"}
    response = client.post("/admin/api/settings", data={
        "mcp_openwebui_trust_headers": "true",
        "mcp_openwebui_username_header": "X-Team-User",
        "mcp_openwebui_groups_header": "X-Team-Groups",
    })
    assert response.status_code == 200
    assert extract_mcp_context(headers).groups == ["team"]
    page = client.get("/admin/settings/advanced").text
    assert "Trust OpenWebUI user headers" in page
    assert "its holder can assert usernames and groups" in page
    assert 'aria-describedby="mcp_openwebui_trust_headers_help"' in page
    saved = catalog.SETTINGS_PATH.read_text()
    (tmp_path / "data").mkdir()
    (tmp_path / "data/settings.json").write_text(saved)
    monkeypatch.chdir(tmp_path)
    loaded = _load_persisted_settings(Settings(_env_file=None))
    assert loaded.mcp_openwebui_trust_headers is True
    assert loaded.mcp_openwebui_username_header == "X-Team-User"
    client.post("/admin/api/settings", data={"mcp_openwebui_trust_headers": "false"})
    with pytest.raises(MCPAuthenticationError):
        extract_mcp_context(headers)


def test_invalid_username_header_cannot_be_saved(client):
    login(client)
    before = settings.model_dump()
    response = client.post("/admin/api/settings", data={
        "mcp_openwebui_trust_headers": "true", "mcp_openwebui_username_header": "not a header",
    })
    assert response.status_code == 422
    assert settings.model_dump() == before
    assert not catalog.SETTINGS_PATH.exists()


def test_download_secret_is_masked_preserved_and_explicitly_cleared(client):
    login(client)
    secret = "download-admin-secret-that-must-not-be-returned"
    response = client.post("/admin/api/settings", data={"source_download_jwt_secret": secret})
    assert response.status_code == 200
    page = client.get("/admin/settings/advanced").text
    assert secret not in page
    assert 'type="password"' in page
    assert "Original document downloads" in page and "Technical answers" in page
    assert client.post("/admin/api/settings", data={
        "source_download_jwt_secret": "", "keep_blank_secrets": "true",
    }).status_code == 200
    assert settings.source_download_jwt_secret == secret
    assert json.loads(catalog.SETTINGS_PATH.read_text())["source_download_jwt_secret"] == secret
    assert client.post("/admin/api/settings", data={
        "clear_source_download_jwt_secret": "true",
    }).status_code == 200
    assert settings.source_download_jwt_secret == ""


def test_answer_thinking_admin_controls_persist_without_changing_other_settings(client):
    login(client)
    original = settings.vllm_model_name
    html = client.get('/admin/settings/models').text
    assert 'name="llm_answer_thinking"' in html and 'Check thinking support' in html
    assert client.post('/admin/api/settings', data={'llm_answer_thinking':'enabled','llm_reasoning_adapter':'auto'}).status_code == 200
    saved = json.loads(catalog.SETTINGS_PATH.read_text())
    assert saved['llm_answer_thinking'] == 'enabled'
    assert settings.llm_answer_thinking == 'enabled' and settings.vllm_model_name == original
    assert client.post('/admin/api/settings', data={'llm_answer_thinking':'invented'}).status_code == 422


def test_thinking_level_saves_and_rejects_unknown_values(client):
    login(client)
    assert 'name="llm_reasoning_effort"' in client.get('/admin/settings/models').text
    assert client.post('/admin/api/settings', data={'llm_reasoning_effort': 'low'}).status_code == 200
    assert json.loads(catalog.SETTINGS_PATH.read_text())['llm_reasoning_effort'] == 'low'
    assert settings.llm_reasoning_effort == 'low'
    assert client.post('/admin/api/settings', data={'llm_reasoning_effort': 'invented'}).status_code == 422
    assert settings.llm_reasoning_effort == 'low'


def test_reasoning_capability_is_authenticated_and_truthful(client, monkeypatch):
    from src.generation import reasoning
    lookup = __import__('unittest.mock', fromlist=['MagicMock']).MagicMock(return_value={
        'supported':True,'default_enabled':False,'mandatory':False,'detail':'Verified metadata.'})
    monkeypatch.setattr(reasoning, 'reasoning_capability', lookup)
    assert client.post('/admin/api/settings/reasoning-capability').status_code == 401
    lookup.assert_not_called()
    login(client)
    response = client.post('/admin/api/settings/reasoning-capability', data={'vllm_model_name':'selected'})
    assert 'Provider default: disabled.' in response.text
    assert lookup.call_args.args[1] == 'selected'


@pytest.mark.parametrize('mode', ['default', 'enabled', 'disabled'])
def test_answer_generation_controls_save_and_reload(client, monkeypatch, tmp_path, mode):
    login(client)
    page = client.get('/admin/settings/models').text
    assert 'Final answer generation' in page
    assert 'name="llm_answer_temperature"' in page
    original_model = settings.vllm_model_name
    assert client.post('/admin/api/settings', data={
        'llm_answer_temperature': '1.0', 'llm_answer_thinking': mode,
    }).status_code == 200
    assert settings.llm_answer_temperature == 1.0
    assert settings.vllm_model_name == original_model
    saved = json.loads(catalog.SETTINGS_PATH.read_text())
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/settings.json').write_text(json.dumps(saved))
    monkeypatch.chdir(tmp_path)
    reloaded = _load_persisted_settings(Settings(_env_file=None))
    assert reloaded.llm_answer_temperature == 1.0
    assert reloaded.llm_answer_thinking == mode


@pytest.mark.parametrize('invalid', ['-0.1', '2.01', 'nan', 'inf', 'bad'])
def test_invalid_temperature_rejects_entire_settings_update(client, invalid):
    login(client)
    before = settings.model_dump()
    assert client.post('/admin/api/settings', data={
        'llm_answer_temperature': invalid, 'llm_answer_thinking': 'disabled',
    }).status_code == 422
    assert settings.model_dump() == before
    assert not catalog.SETTINGS_PATH.exists()


@pytest.mark.parametrize('mode', ['default', 'enabled', 'disabled'])
def test_playground_preview_uses_live_answer_controls(client, monkeypatch, mode):
    from unittest.mock import MagicMock
    from src.generation import llm_client
    from src.agent.synthesizer import EvidencePack
    login(client)
    monkeypatch.setattr(settings, 'llm_answer_temperature', 1.0)
    monkeypatch.setattr(settings, 'llm_answer_thinking', mode)
    monkeypatch.setitem(routes._playground_jobs, 'sampling-test', {
        'stream_ready': True,
        'stream_context': {'context': 'evidence', 'question': 'q', 'evidence_pack': EvidencePack()},
    })
    gen = MagicMock(return_value=iter(['SAURON_STATUS: insufficient_evidence']))
    monkeypatch.setattr(llm_client, 'generate_stream', gen)
    response = client.get('/admin/api/playground/stream/sampling-test')
    assert response.status_code == 200
    assert '"done": true' in response.text
    assert gen.call_args.kwargs['temperature'] == 1.0
    assert gen.call_args.kwargs.get('reasoning_mode', 'default') == mode


def test_local_embedding_controls_live_and_validated(client):
    login(client)
    names = {'embedding_batch_size': 12, 'embedding_cpu_threads': 2,
             'embedding_cpu_interop_threads': 1, 'embedding_worker_memory_mb': 2048,
             'embedding_worker_timeout_seconds': 90, 'embedding_worker_idle_seconds': 120}
    page = client.get('/admin/settings/models')
    assert page.status_code == 200
    for name in names:
        assert f'name="{name}"' in page.text and f'for="{name}"' in page.text
    assert 'embedding-status' in page.text
    response = client.post('/admin/api/settings', data=names)
    assert response.status_code == 200 and 'Restart Sauron' not in response.text
    restarted = Settings.model_validate(Settings().model_dump() | json.loads(catalog.SETTINGS_PATH.read_text()))
    for name, value in names.items():
        assert getattr(settings, name) == getattr(restarted, name) == value
    before = settings.model_dump()
    for change in [{'embedding_batch_size': 0}, {'embedding_cpu_threads': -1},
                   {'embedding_cpu_interop_threads': 0}, {'embedding_worker_memory_mb': 127}]:
        assert client.post('/admin/api/settings', data=change).status_code == 422
        assert settings.model_dump() == before


def test_embedding_status_requires_admin(client):
    assert client.get('/admin/api/settings/embedding-status').status_code == 401
    login(client)
    response = client.get('/admin/api/settings/embedding-status')
    assert response.status_code == 200 and 'processor thread' in response.text


def test_embedding_status_shows_automatic_memory_recovery(client, monkeypatch):
    from src.ingestion import embedding_isolation
    monkeypatch.setattr(embedding_isolation, 'embedding_worker_status', lambda: {
        'state': 'warm', 'effective_threads': 4, 'effective_interop_threads': 1,
        'last_request': {'passages': 64, 'batch_size': 8, 'requested_batch_size': 32,
                         'memory_retries': 2, 'threads': 4, 'interop': 1,
                         'seconds': 10, 'passages_per_second': 6.4,
                         'queue_seconds': 0, 'reused': False},
    })
    login(client)
    response = client.get('/admin/api/settings/embedding-status')
    assert response.status_code == 200
    assert '8 at once' in response.text and 'You asked for 32 at once' in response.text
    assert 'ran out of memory 2 times' in response.text


@pytest.mark.parametrize('environment', [None, '', '   '])
def test_diagram_panel_values_apply_when_environment_is_unset_or_empty(client, monkeypatch, tmp_path, environment):
    from src.config import DIAGRAM_LINK_FIELDS
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(catalog, 'SETTINGS_PATH', tmp_path/'data/settings.json')
    for name in DIAGRAM_LINK_FIELDS:
        if environment is None:
            monkeypatch.delenv(name.upper(), raising=False)
        else:
            monkeypatch.setenv(name.upper(), environment)
    login(client)
    values = {'figure_public_base_url':'https://diagrams.test', 'figure_link_ttl_seconds':'120',
              'figure_link_signing_secret':'saved-diagram-secret-of-at-least-32-chars'}
    response = client.post('/admin/api/settings', data=values)
    assert response.status_code == 200
    reloaded = _load_persisted_settings(Settings())
    for name, value in values.items():
        assert str(getattr(settings, name)) == value
        assert str(getattr(reloaded, name)) == value
    page = client.get('/admin/settings/answers').text
    assert 'Inline diagrams' in page
    for name in values:
        assert f'name="{name}"' in page and f'for="{name}"' in page
        assert f'aria-describedby="{name}_help"' in page
    assert values['figure_link_signing_secret'] not in page


ENVIRONMENT = {'figure_public_base_url':'https://environment.test', 'figure_link_ttl_seconds':'300',
               'figure_link_signing_secret':'environment-diagram-secret-at-least-32-chars'}
PANEL = {'figure_public_base_url':'https://control-panel.test', 'figure_link_ttl_seconds':'60',
         'figure_link_signing_secret':'control-panel-diagram-secret-at-least-32-chars'}


@pytest.fixture
def started_with_environment(client, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(catalog, 'SETTINGS_PATH', tmp_path/'data/settings.json')
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name.upper(), value)
        monkeypatch.setattr(settings, name, getattr(Settings(), name))
    login(client)
    return client


def in_force():
    """The three settings now, which have to be the same after a restart."""
    now, reloaded = ({name: str(getattr(s, name)) for name in ENVIRONMENT} for s in (settings, _load_persisted_settings(Settings())))
    assert now == reloaded
    return now


def test_what_is_saved_in_the_panel_wins_over_the_environment(started_with_environment):
    client = started_with_environment
    assert client.post('/admin/api/settings', data=PANEL).status_code == 200
    assert in_force() == PANEL
    for section in ('answers', 'advanced'):
        page = client.get('/admin/settings/'+section).text
        assert 'FIGURE_PUBLIC_BASE_URL is also set in the environment' in page
        assert 'https://environment.test' in page and 'value="https://control-panel.test"' in page
        assert ENVIRONMENT['figure_link_signing_secret'] not in page and PANEL['figure_link_signing_secret'] not in page
    assert client.post('/admin/api/settings', data={
        'keep_blank_secrets':'true', 'figure_link_signing_secret':'', 'query_cache_mode':'off'}).status_code == 200
    assert in_force() == PANEL


def test_removing_what_was_saved_goes_back_to_the_environment(started_with_environment):
    client = started_with_environment
    assert client.post('/admin/api/settings', data=PANEL).status_code == 200
    assert client.post('/admin/api/settings', data={
        'figure_public_base_url':'', 'clear_figure_link_signing_secret':'true'}).status_code == 200
    assert in_force() == ENVIRONMENT | {'figure_link_ttl_seconds':'60'}
    assert ENVIRONMENT['figure_link_signing_secret'] not in catalog.SETTINGS_PATH.read_text()


def test_the_panel_shows_what_is_in_force_and_saving_it_unchanged_changes_nothing(started_with_environment, monkeypatch):
    client = started_with_environment
    page = client.get('/admin/settings/answers').text
    assert 'value="https://environment.test"' in page and 'value="300"' in page
    shown = {'figure_public_base_url':'https://environment.test', 'figure_link_ttl_seconds':'300',
             'figure_link_signing_secret':'', 'keep_blank_secrets':'true'}
    assert client.post('/admin/api/settings', data=shown).status_code == 200
    assert in_force() == ENVIRONMENT
    monkeypatch.setenv('FIGURE_LINK_TTL_SECONDS', '400')
    assert _load_persisted_settings(Settings()).figure_link_ttl_seconds == 400


def test_the_built_in_value_can_be_chosen_against_the_environment(started_with_environment):
    assert started_with_environment.post('/admin/api/settings', data={'figure_link_ttl_seconds':'900'}).status_code == 200
    assert in_force() == ENVIRONMENT | {'figure_link_ttl_seconds':'900'}


def test_files_of_earlier_versions_hold_values_that_nobody_chose(started_with_environment):
    """They held all settings, also untouched ones, with what is built in."""
    catalog.SETTINGS_PATH.parent.mkdir()
    old = Settings().model_dump() | {'figure_public_base_url':'', 'figure_link_ttl_seconds':900, 'figure_link_signing_secret':''}
    catalog.SETTINGS_PATH.write_text(json.dumps(old))
    assert in_force() == ENVIRONMENT
    catalog.SETTINGS_PATH.write_text(json.dumps(old | {'figure_public_base_url':'https://control-panel.test'}))
    assert _load_persisted_settings(Settings()).figure_public_base_url == 'https://control-panel.test'
    # The next save must not turn the untouched ones into choices.
    assert started_with_environment.post('/admin/api/settings', data={'query_cache_mode':'off'}).status_code == 200
    assert in_force() == ENVIRONMENT | {'figure_public_base_url':'https://control-panel.test'}


def test_saving_one_setting_leaves_all_others_to_the_environment(started_with_environment, monkeypatch):
    client = started_with_environment
    first = {'vllm_model_name':'model-one', 'vllm_api_key':'first-made-up-key', 'answer_max_images':'3', 'chunk_size':'700'}
    for name, value in first.items():
        monkeypatch.setenv(name.upper(), value)
        monkeypatch.setattr(settings, name, getattr(Settings(), name))
    assert client.post('/admin/api/settings', data={'query_cache_mode':'off', 'answer_max_images':'4'}).status_code == 200
    assert 'first-made-up-key' not in catalog.SETTINGS_PATH.read_text()
    for name, value in {'vllm_model_name':'model-two', 'vllm_api_key':'second-made-up-key', 'answer_max_images':'1', 'chunk_size':'800'}.items():
        monkeypatch.setenv(name.upper(), value)
    restarted = _load_persisted_settings(Settings())
    assert (restarted.vllm_model_name, restarted.vllm_api_key, restarted.chunk_size) == ('model-two', 'second-made-up-key', 800)
    assert restarted.answer_max_images == 4 and restarted.query_cache_mode == 'off', 'chosen in the panel'


def test_an_env_file_edited_while_sauron_runs_counts_after_the_restart(started_with_environment, monkeypatch, tmp_path):
    monkeypatch.delenv('VLLM_MODEL_NAME', raising=False)
    (tmp_path/'.env').write_text('VLLM_MODEL_NAME=model-two\n')
    monkeypatch.setattr(settings, 'vllm_model_name', 'model-one')  # what it was started with
    data = {'vllm_model_name':'model-one', 'answer_max_images':'4'}  # the page still shows the old one
    assert started_with_environment.post('/admin/api/settings', data=data).status_code == 200
    restarted = _load_persisted_settings(Settings())
    assert (restarted.vllm_model_name, restarted.answer_max_images) == ('model-two', 4)


def test_a_setting_that_was_switched_off_in_the_panel_stays_off(started_with_environment, monkeypatch):
    monkeypatch.setenv('OPENWEBUI_SHOW_DRAFT', 'true')
    monkeypatch.setattr(settings, 'openwebui_show_draft', True)
    for data in ({'openwebui_show_draft':'false'}, {'query_cache_mode':'off'}):
        assert started_with_environment.post('/admin/api/settings', data=data).status_code == 200
        assert _load_persisted_settings(Settings()).openwebui_show_draft is False


def test_an_update_keeps_everything_in_the_file_of_an_earlier_version(started_with_environment, monkeypatch):
    """Nobody can tell there which settings were chosen, so all of them stay as they were."""
    catalog.SETTINGS_PATH.parent.mkdir()
    old = Settings().model_dump() | {'vllm_model_name':'model-of-before', 'answer_max_images':2}
    catalog.SETTINGS_PATH.write_text(json.dumps(old))
    monkeypatch.setattr(settings, 'vllm_model_name', 'model-of-before')
    monkeypatch.setenv('VLLM_MODEL_NAME', 'model-one')
    monkeypatch.setenv('ANSWER_MAX_IMAGES', '3')
    for _ in range(2):
        restarted = _load_persisted_settings(Settings())
        assert (restarted.vllm_model_name, restarted.answer_max_images) == ('model-of-before', 2)
        assert started_with_environment.post('/admin/api/settings', data={'query_cache_mode':'off', 'answer_max_images':'2'}).status_code == 200


def test_unrelated_save_does_not_persist_environment_diagram_secret(client, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    secret = 'environment-only-secret-do-not-save-32-chars'
    monkeypatch.setenv('FIGURE_LINK_SIGNING_SECRET', secret)
    monkeypatch.setattr(settings, 'figure_link_signing_secret', secret)
    login(client)
    assert client.post('/admin/api/settings', data={'query_cache_mode':'off'}).status_code == 200
    assert secret not in catalog.SETTINGS_PATH.read_text()
    assert settings.figure_link_signing_secret == secret


def test_dotenv_counts_until_the_panel_or_the_process_says_otherwise(client, monkeypatch, tmp_path):
    from src.config import DIAGRAM_LINK_FIELDS
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(catalog, 'SETTINGS_PATH', tmp_path/'data/settings.json')
    for name in DIAGRAM_LINK_FIELDS:
        monkeypatch.delenv(name.upper(), raising=False)
    (tmp_path/'.env').write_text('FIGURE_PUBLIC_BASE_URL=https://dotenv.test\nFIGURE_LINK_TTL_SECONDS=240\n')
    login(client)
    assert client.post('/admin/api/settings', data={
        'figure_public_base_url':'https://saved.test','figure_link_ttl_seconds':'90',
    }).status_code == 200
    reloaded = _load_persisted_settings(Settings())
    assert reloaded.figure_public_base_url == 'https://saved.test'
    assert reloaded.figure_link_ttl_seconds == 90
    catalog.SETTINGS_PATH.unlink()
    assert _load_persisted_settings(Settings()).figure_public_base_url == 'https://dotenv.test'
    monkeypatch.setenv('FIGURE_PUBLIC_BASE_URL', '')
    monkeypatch.setenv('FIGURE_LINK_TTL_SECONDS', '360')
    reloaded = _load_persisted_settings(Settings())
    assert reloaded.figure_public_base_url == ''
    assert reloaded.figure_link_ttl_seconds == 360
