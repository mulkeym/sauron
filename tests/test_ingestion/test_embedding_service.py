"""An outside embedding service: what it is sent, and what happens when it fails."""
import pytest
import requests

from src.config import settings
from src.ingestion import embedder
from src.retrieval import services


class Reply:
    def __init__(self, body=None, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self.body


@pytest.fixture
def service(monkeypatch):
    """A service whose vector for a text is its length. It takes texts of up to 1,000 characters."""
    services.forget()
    for name, value in {"embedding_mode": "api", "embedding_api_url": "http://vectors/v1/", "embedding_model_name": "nemotron-embed-1b",
                        "embedding_api_key": "", "embedding_dimension": 0, "embedding_max_chars": 0,
                        "embedding_query_prefix": "", "embedding_passage_prefix": ""}.items():
        monkeypatch.setattr(settings, name, value)
    calls = []

    def post(url, json, headers=None, **_):
        texts = json["input"]
        calls.append({"url": url, "headers": headers, "texts": texts, "model": json["model"]})
        if any(len(t) > 1000 for t in texts):
            return Reply(status=400)
        return Reply({"data": [{"index": i, "embedding": [float(len(t)), 1.0]} for i, t in reversed(list(enumerate(texts)))]})
    monkeypatch.setattr(embedder.requests, "post", post)
    yield calls
    services.forget()


def test_the_vectors_come_back_in_the_order_of_the_texts(service):
    texts = ["a" * n for n in range(1, 60)]
    assert [v[0] for v in embedder.embed_texts(texts)] == [len("passage: ") + n for n in range(1, 60)]
    assert service[0]["url"] == "http://vectors/v1/embeddings"


@pytest.mark.parametrize("model, question, passage", [
    ("nemotron-embed-1b", "query: ", "passage: "), ("nvidia/Nemotron-3.5-Embed-1B", "query: ", "passage: "),
    ("nomic-ai/nomic-embed-text-v1", "search_query: ", "search_document: "), ("something-else", "", "")])
def test_the_text_in_front_follows_from_the_model(service, monkeypatch, model, question, passage):
    monkeypatch.setattr(settings, "embedding_model_name", model)
    embedder.embed_query("x")
    embedder.embed_texts(["x"])
    assert [call["texts"] for call in service] == [[question + "x"], [passage + "x"]]


def test_the_text_in_front_can_be_set(service, monkeypatch):
    monkeypatch.setattr(settings, "embedding_query_prefix", "Q> ")
    monkeypatch.setattr(settings, "embedding_passage_prefix", "P> ")
    embedder.embed_query("x")
    embedder.embed_texts(["x"])
    assert [call["texts"] for call in service] == [["Q> x"], ["P> x"]]


def test_the_key_is_only_sent_if_there_is_one(service, monkeypatch):
    embedder.embed_query("x")
    monkeypatch.setattr(settings, "embedding_api_key", "test-value")
    embedder.embed_query("x")
    assert [call["headers"] for call in service] == [{}, {"Authorization": "Bearer test-value"}]


def test_a_text_that_is_too_long_for_the_service_is_shortened_until_it_fits(service):
    vectors = embedder.embed_texts(["short", "a" * 3000])
    assert vectors[0][0] == len("passage: short") and 500 < vectors[1][0] <= 1000


def test_the_longest_text_can_be_set(service, monkeypatch):
    monkeypatch.setattr(settings, "embedding_max_chars", 100)
    assert embedder.embed_texts(["a" * 3000])[0][0] == 100


@pytest.mark.parametrize("failure", [requests.ConnectionError("off"), requests.Timeout("slow")])
def test_a_service_that_is_off_is_asked_once_and_reported(service, monkeypatch, failure):
    tried = []

    def post(*args, **kwargs):
        tried.append(1)
        raise failure
    monkeypatch.setattr(embedder.requests, "post", post)
    with pytest.raises(services.NotAvailable, match="embedding service"):
        embedder.embed_texts(["a", "b", "c"])
    assert len(tried) == 1 and services.state(services.EMBEDDING)["working"] is False


@pytest.mark.parametrize("body", [{}, {"data": []}, {"data": [{"index": 0, "embedding": []}]},
                                  {"data": [{"index": 0, "embedding": [float("nan"), 1.0]}]}])
def test_an_unusable_reply_is_an_error(service, monkeypatch, body):
    monkeypatch.setattr(embedder.requests, "post", lambda *a, **k: Reply(body))
    with pytest.raises(services.NotAvailable):
        embedder.embed_texts(["a"])


def test_a_question_is_not_compared_to_vectors_of_another_size(service, monkeypatch):
    monkeypatch.setattr(settings, "embedding_dimension", 768)
    with pytest.raises(services.NotAvailable, match="768"):
        embedder.embed_query("x")
