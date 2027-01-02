"""The page Models: the services outside of Sauron, their keys, and the time a search may take."""
import json
import re

import pytest
import requests

from src.admin import settings_catalog as catalog
from src.config import Settings, settings
from src.retrieval import index_model, services
from tests.test_admin.test_answer_settings import client, login  # noqa: F401 (client is a fixture)
from tests.test_admin.test_overview import seen

SECRET = "do-not-display-this"


class Reply:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for this address", response=self)


@pytest.fixture
def admin(client):  # noqa: F811
    login(client)
    index_model.reset()
    services.forget()
    yield client
    index_model.reset()


@pytest.fixture
def server(monkeypatch):
    """A server with models. It remembers what it was asked."""
    calls = []

    def post(url, json=None, headers=None, **k):
        calls.append((url, json, headers))
        if url.endswith("/rerank"):
            return Reply({"results": [{"index": i, "relevance_score": -3.4 if "power button" in d.lower() else -3.8} for i, d in enumerate(json["documents"])]})
        return Reply({"data": [{"index": i, "embedding": [0.6, 0.8, 0.0, 0.0]} for i, _ in enumerate(json["input"])]})

    def get(url, headers=None, **k):
        calls.append((url, None, headers))
        return Reply({"data": [{"id": "big"}, {"id": "small"}]})
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)
    return calls


def save(admin, **fields):
    return admin.post("/admin/api/settings", data=fields)


def saved():
    return json.loads(catalog.SETTINGS_PATH.read_text())


def part(html, name):
    """The part of the page that is shown for a choice such as embedding_mode=api, and whether it is hidden at first."""
    tag = re.search(rf'<(\w+)[^>]*data-when="{name}"([^>]*)>', html)
    return tag and "hidden" in tag[0]


# --- The page --------------------------------------------------------------

def test_the_page_offers_both_services_and_their_limits(admin):
    page = admin.get("/admin/settings/models").text
    for name in ("embedding_mode", "embedding_api_url", "embedding_api_key", "embedding_model_name", "embedding_query_prefix",
                 "embedding_passage_prefix", "embedding_max_chars", "rerank_mode", "rerank_api_url", "rerank_api_key", "rerank_api_model",
                 "search_time_limit_seconds", "async_query_timeout_seconds"):
        assert f'name="{name}"' in page and f'for="{name}"' in page, name
    words = seen(page)
    assert "0 sets no limit" in words and "read again" not in words.split("Embedding model")[1].split("Reranker")[0].replace("don't have to be read again", "")


def test_what_belongs_to_the_other_choice_is_hidden(admin, monkeypatch):
    page = admin.get("/admin/settings/models").text
    assert part(page, "embedding_mode=api") is True and part(page, "embedding_mode=local") is False and part(page, "rerank_mode=api") is True
    monkeypatch.setattr(settings, "embedding_mode", "api")
    monkeypatch.setattr(settings, "rerank_mode", "api")
    page = admin.get("/admin/settings/models").text
    assert part(page, "embedding_mode=api") is False and part(page, "embedding_mode=local") is True and part(page, "rerank_mode=api") is False


def test_the_built_in_models_are_the_default():
    fresh = Settings(_env_file=None)
    assert (fresh.embedding_mode, fresh.rerank_mode) == ("local", "local")


@pytest.mark.parametrize("name", ["vllm_api_key", "embedding_api_key", "rerank_api_key"])
def test_a_key_is_never_part_of_the_page_and_stays_until_it_is_removed(admin, name):
    assert save(admin, **{name: SECRET}).status_code == 200
    page = admin.get("/admin/settings/models").text
    assert SECRET not in page and "A key is saved" in page
    assert save(admin, **{name: "", "keep_blank": name}).status_code == 200
    assert saved()[name] == SECRET
    assert save(admin, **{name: "", "keep_blank": name, "clear_" + name: "true"}).status_code == 200
    assert saved()[name] == ""


# --- Saving ----------------------------------------------------------------

def test_the_reranker_and_the_time_limits_count_at_once(admin):
    answer = save(admin, rerank_mode="api", rerank_api_url="http://ranks/v1", rerank_api_model="big", search_time_limit_seconds="0", async_query_timeout_seconds="60")
    assert answer.status_code == 200 and "Restart" not in answer.text
    assert (settings.rerank_mode, settings.rerank_api_url, settings.search_time_limit_seconds) == ("api", "http://ranks/v1", 0)
    assert settings.answer_time_limit is None
    save(admin, search_time_limit_seconds="1800")
    assert settings.answer_time_limit == 1860
    assert save(admin, search_time_limit_seconds="-1").status_code == 422


@pytest.mark.parametrize("fields, missing", [
    ({"rerank_mode": "api", "rerank_api_url": "", "rerank_api_model": "big"}, "address of the reranker"),
    ({"rerank_mode": "api", "rerank_api_url": "http://ranks/v1", "rerank_api_model": " "}, "model of the reranker")])
def test_an_incomplete_service_is_not_saved(admin, fields, missing):
    """Otherwise Sauron would quietly go on with its own reranker."""
    answer = save(admin, **fields)
    assert answer.status_code == 422 and missing in answer.text and settings.rerank_mode == "local"


def test_the_space_at_the_end_of_a_prefix_counts(admin):
    save(admin, embedding_query_prefix="Query: ", embedding_passage_prefix="   ")
    assert saved()["embedding_query_prefix"] == "Query: " and saved().get("embedding_passage_prefix", "") == ""


def test_back_to_the_built_in_model_leaves_nothing_of_the_other_one(admin, monkeypatch):
    for name, value in {"embedding_mode": "api", "embedding_model_name": "big", "embedding_query_prefix": "q: ", "embedding_passage_prefix": "p: ",
                        "embedding_max_chars": 900}.items():
        monkeypatch.setattr(settings, name, value)
    save(admin, embedding_mode="local", embedding_model_name="big", embedding_query_prefix="q: ", embedding_passage_prefix="p: ", embedding_max_chars="900")
    now = saved()
    assert now["embedding_model_name"] == Settings.model_fields["embedding_model_name"].default
    assert (now["embedding_query_prefix"], now["embedding_passage_prefix"], now["embedding_max_chars"]) == ("", "", 0)


def test_another_built_in_model_stays_when_the_page_is_saved(admin, monkeypatch):
    save(admin, embedding_mode="local", embedding_model_name="org/own-model")
    monkeypatch.setattr(settings, "embedding_model_name", "org/own-model")  # once Sauron has changed to it
    save(admin, embedding_mode="local", embedding_model_name="org/own-model")
    assert saved()["embedding_model_name"] == "org/own-model"


def test_the_size_of_the_vectors_is_measured_and_never_asks_for_a_restart(admin, monkeypatch):
    save(admin, prf_enabled="true")
    monkeypatch.setattr(settings, "embedding_dimension", 2048)  # measured with another model
    answer = save(admin, prf_enabled="false", embedding_dimension="5")
    assert "embedding_dimension" not in answer.text and "Restart" not in answer.text
    assert settings.embedding_dimension == 2048
    assert 'name="embedding_dimension"' not in admin.get("/admin/settings/advanced").text


def test_another_embedding_model_says_what_happens_next(admin, server):
    answer = save(admin, embedding_mode="api", embedding_api_url="http://vectors/v1", embedding_model_name="big")
    assert "changing to the embedding model big" in seen(answer.text) and settings.embedding_mode == "local"
    assert "computes their numbers again" in seen(answer.text) and "no questions" in seen(answer.text)
    page = admin.get("/admin/settings/models").text
    assert 'value="http://vectors/v1"' in page and part(page, "embedding_mode=api") is False, "the page shows what was saved, not what still runs"


# --- Trying a service ------------------------------------------------------

def test_the_reranker_is_tested_with_a_question_it_has_to_get_right(admin, server, monkeypatch):
    form = {"rerank_api_url": "http://ranks/v1/", "rerank_api_model": "big", "rerank_api_key": SECRET}
    answer = admin.post("/admin/api/settings/test-reranker", data=form)
    assert "status-ok" in answer.text and "big works" in answer.text and SECRET not in answer.text
    [(url, body, headers)] = server
    assert url == "http://ranks/v1/rerank" and body["model"] == "big" and headers == {"Authorization": f"Bearer {SECRET}"}
    monkeypatch.setattr(requests, "post", lambda url, json=None, **k: Reply({"results": [
        {"index": i, "relevance_score": float(i == 0)} for i, _ in enumerate(json["documents"])]}))
    wrong = admin.post("/admin/api/settings/test-reranker", data=form)
    assert "status-err" in wrong.text and "wrong passage first" in wrong.text
    monkeypatch.setattr(requests, "post", lambda *a, **k: Reply({}, 404))
    assert "status-err" in admin.post("/admin/api/settings/test-reranker", data=form).text
    assert services.state(services.RERANKER)["working"] is None, "a test says nothing about the service in use"


def test_the_embedding_service_is_tested_with_its_key_and_prefixes(admin, server, monkeypatch):
    form = {"embedding_mode": "api", "embedding_api_url": "http://vectors/v1/", "embedding_model_name": "big", "embedding_api_key": SECRET,
            "embedding_query_prefix": "Ask: "}
    answer = admin.post("/admin/api/settings/test-embedding", data=form)
    assert "big works" in answer.text and "4 numbers" in answer.text and SECRET not in answer.text
    url, body, headers = server[0]
    assert url == "http://vectors/v1/embeddings" and body["input"][0].startswith("Ask: ") and headers == {"Authorization": f"Bearer {SECRET}"}
    monkeypatch.setattr(requests, "post", lambda *a, **k: Reply({"error": "x"}, 401))
    refused = admin.post("/admin/api/settings/test-embedding", data=form)
    assert "status-err" in refused.text and "401" in refused.text


def test_a_saved_key_is_used_for_a_test_if_none_was_typed(admin, server):
    save(admin, embedding_api_key=SECRET, rerank_api_key=SECRET)
    for path, form in (("list-embedding-models", {"embedding_api_url": "http://vectors/v1"}), ("list-rerank-models", {"rerank_api_url": "http://ranks/v1"}),
                       ("test-embedding", {"embedding_mode": "api", "embedding_api_url": "http://vectors/v1", "embedding_model_name": "big"}),
                       ("test-reranker", {"rerank_api_url": "http://ranks/v1", "rerank_api_model": "big"})):
        server.clear()
        assert "status-err" not in admin.post(f"/admin/api/settings/{path}", data=form).text
        assert server[0][2] == {"Authorization": f"Bearer {SECRET}"}, path


def test_a_name_can_be_typed_if_the_server_lists_none(admin, server, monkeypatch):
    listed = admin.post("/admin/api/settings/list-rerank-models", data={"rerank_api_url": "http://ranks/v1", "rerank_api_model": ""}).text
    assert "<select" in listed and 'value="big"' in listed and 'value=""' not in listed
    monkeypatch.setattr(requests, "get", lambda *a, **k: Reply({}, 404))
    typed = admin.post("/admin/api/settings/list-rerank-models", data={"rerank_api_url": "http://ranks/v1", "rerank_api_model": "mine"}).text
    assert '<input type="text"' in typed and 'value="mine"' in typed and "404" in typed


def test_the_model_in_sauron_is_not_offered_for_another_server(admin, server):
    listed = admin.post("/admin/api/settings/list-embedding-models", data={
        "embedding_api_url": "http://vectors/v1", "embedding_model_name": settings.embedding_model_name}).text
    assert settings.embedding_model_name not in listed and 'value="big"' in listed


# --- What the index was made with ------------------------------------------

def test_the_page_says_which_model_the_index_belongs_to(admin, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "lance"))
    assert seen(admin.get("/admin/api/settings/index-status").text) == ""
    index_model.record_path().parent.mkdir(parents=True)
    index_model.record_path().write_text(json.dumps({"model": "big", "mode": "api", "size": 2048, "passage_prefix": ""}))
    assert "stored for big, with 2,048 numbers for each passage" in seen(admin.get("/admin/api/settings/index-status").text)
    index_model._set(state=index_model.COMPUTING, done=340, total=1363)
    now = admin.get("/admin/api/settings/index-status").text
    assert "340 of 1,363" in seen(now) and 'role="progressbar"' in now and "--share: 24%" in now
    index_model._set(error="refused")
    assert "keeps trying" in seen(admin.get("/admin/api/settings/index-status").text)


@pytest.mark.parametrize("path", ["index-status", "test-reranker", "list-rerank-models"])
def test_only_administrators_get_there(client, path):  # noqa: F811
    call = client.get if path == "index-status" else client.post
    assert call(f"/admin/api/settings/{path}").status_code == 401


@pytest.mark.parametrize("search, rest, limit", [(900, 600, 1500), (0, 600, None), (1800, 60, 1860)])
def test_the_limit_of_a_whole_answer_leaves_the_search_its_time(monkeypatch, search, rest, limit):
    monkeypatch.setattr(settings, "search_time_limit_seconds", search)
    monkeypatch.setattr(settings, "async_query_timeout_seconds", rest)
    assert settings.answer_time_limit == limit
