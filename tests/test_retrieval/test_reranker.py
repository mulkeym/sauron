"""An outside reranking service, and the built-in reranker that stands in for it."""
import pytest
import requests

from src.config import settings
from src.retrieval import reranker, services
from src.retrieval.models import ChunkMetadata, RetrievedChunk


class Reply:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")

    def json(self):
        return self.body


@pytest.fixture
def service(monkeypatch):
    """A service that scores a text by its length, and answers best first."""
    services.forget()
    for name, value in {"rerank_mode": "api", "rerank_api_url": "http://ranks/v1/", "rerank_api_model": "big", "rerank_api_key": ""}.items():
        monkeypatch.setattr(settings, name, value)
    calls = []

    def post(url, json, headers, **_):
        calls.append({"url": url, "headers": headers, **json})
        ranked = sorted(range(len(json["documents"])), key=lambda i: -len(json["documents"][i]))
        return Reply({"results": [{"index": i, "relevance_score": len(json["documents"][i]) / 10 - 4} for i in ranked]})
    monkeypatch.setattr(reranker.requests, "post", post)
    yield calls
    services.forget()


def built_in(question, texts):
    return [0.5] * len(texts)


def test_scores_come_back_in_the_order_of_the_passages(service):
    assert reranker.scores("q", ["a" * 10, "a" * 30, "a" * 20], built_in) == ([-3.0, -1.0, -2.0], False)
    assert service[0]["url"] == "http://ranks/v1/rerank" and service[0]["model"] == "big" and service[0]["top_n"] == 3
    assert services.state(services.RERANKER)["working"] is True


def test_many_passages_are_sent_in_parts(service):
    texts = ["a" * n for n in range(1, 101)]
    found, _ = reranker.scores("q", texts, built_in)
    assert [round(s, 1) for s in found] == [round(n / 10 - 4, 1) for n in range(1, 101)]
    assert len(service) == 4 and all(len(call["documents"]) <= reranker.BATCH for call in service)


def test_the_key_is_only_sent_if_there_is_one(service, monkeypatch):
    reranker.scores("q", ["a"], built_in)
    monkeypatch.setattr(settings, "rerank_api_key", "test-value")
    reranker.scores("q", ["a"], built_in)
    assert [call["headers"] for call in service] == [{}, {"Authorization": "Bearer test-value"}]


@pytest.mark.parametrize("reply", [
    Reply({}, 500), Reply({"results": []}), Reply({"results": [{"index": 0, "relevance_score": float("nan")}]}),
    Reply({"results": [{"index": 4, "relevance_score": 1}]}), Reply({"other": 1})])
def test_the_built_in_reranker_stands_in_for_a_failing_service(service, monkeypatch, reply):
    monkeypatch.setattr(reranker.requests, "post", lambda *a, **k: reply)
    assert reranker.scores("q", ["a"], built_in) == ([0.5], True)
    assert services.state(services.RERANKER)["working"] is False


def test_a_service_that_failed_is_left_alone_for_a_while(service, monkeypatch):
    tried = []

    def post(*args, **kwargs):
        tried.append(1)
        raise requests.ConnectionError("off")
    monkeypatch.setattr(reranker.requests, "post", post)
    for _ in range(3):
        assert reranker.scores("q", ["a"], built_in)[1]
    assert len(tried) == 1
    monkeypatch.setattr(services, "REST", 0)
    reranker.scores("q", ["a"], built_in)
    assert len(tried) == 2


def test_the_built_in_reranker_is_the_default(service, monkeypatch):
    from src.config import Settings
    assert Settings.model_fields["rerank_mode"].default == "local"
    monkeypatch.setattr(settings, "rerank_mode", "local")
    assert reranker.scores("q", ["a", "b"], built_in) == ([0.5, 0.5], False) and not service


def test_nothing_to_score_asks_nobody(service):
    assert reranker.scores("q", [], built_in) == ([], False) and not service


class Store:
    """The search of a store without its database."""
    from src.retrieval.vector_store import VectorStore
    hybrid_search_reranked = VectorStore.hybrid_search_reranked

    def __init__(self, texts):
        self.texts, self.asked = texts, []

    def hybrid_search(self, vector, text_query, user_groups, top_k, tier=None, doc_ids=None):
        self.asked.append((user_groups, top_k, tier, doc_ids))
        return [RetrievedChunk(text=t, score=0, metadata=ChunkMetadata(doc_id="d", filename="f.pdf", chunk_index=i, start_char=0, doc_type="pdf", acl_groups=["ops"])) for i, t in enumerate(self.texts)][:top_k]

    def fit(self, question, texts):
        return built_in(question, texts)

    def _get_cross_encoder(self):
        raise AssertionError("the built-in reranker was asked")

    def _build_filter(self, *args):
        return ""


def test_a_search_of_the_store_uses_the_service(service):
    store = Store(["a" * 10, "a" * 30, "a" * 20, "a" * 5])
    found = store.hybrid_search_reranked([1.0], "q", ["ops"], 2, "small", ["d"])
    assert [len(c.text) for c in found] == [30, 20] and store.asked == [(["ops"], 4, "small", ["d"])], "more are found than used, within the same limits"
    assert found[0].score > found[1].score


def test_rows_of_tables_keep_the_built_in_reranker(service):
    """Which rows count depends on the size of its scores."""
    store = Store(["a", "aa"])
    store.hybrid_search_reranked([1.0], "q", ["ops"], 2, "table_row")
    assert not service and store.asked == [(["ops"], 2, "table_row", None)]


def test_a_search_of_the_store_survives_two_failing_rerankers(service, monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("off")
    monkeypatch.setattr(reranker.requests, "post", fail)
    store = Store(["a", "aa", "aaa"])
    store.fit = fail
    assert [c.text for c in store.hybrid_search_reranked([1.0], "q", ["ops"], 2)] == ["a", "aa"]
