"""How well passages answer a question.

The built-in model scores them, unless an outside service is configured. If that one fails, the built-in
model takes over, because an order from a smaller model is better than none.
"""
from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor

import requests

from src.config import settings
from src.retrieval import services

logger = logging.getLogger(__name__)

BATCH, AT_ONCE = 32, 4
MOST_CHARS = 8000  # of a passage, so that an unusually long one doesn't exceed the service's limit
PATIENCE = (5, 60)  # seconds for the connection, and for the answer
FELL_BACK = ("The reranking service didn't answer, so Sauron put the passages in order with its built-in reranker. "
             "That takes longer, and the order can be less exact.")


def text_of(chunk) -> str:
    """What a passage is judged by: the names of its file and section, and its own text. The summary of the
    file, which stands in front of every passage of it, would make them all look alike."""
    from src.agent.quote_support import primary_text
    m = chunk.metadata
    return "\n".join(dict.fromkeys(x for x in (m.filename, m.section_path or m.section_title or "", primary_text(chunk.text)) if x))


def to_one(chunks) -> None:
    """Every reranker has its own scale. After this, 1 is the best of these passages, and 0 the last."""
    values = [c.score for c in chunks]
    low, span = min(values, default=0.0), max(values, default=0.0) - min(values, default=0.0)
    for c in chunks:
        c.score = (c.score - low) / span if span else 1.0


def put_in_order(question: str, chunks: list, built_in) -> None:
    """Best first, with scores from 1 down to 0."""
    for chunk, score in zip(chunks, scores(question, [text_of(c) for c in chunks], built_in)[0]):
        chunk.score = score
    chunks.sort(key=lambda c: -c.score)
    to_one(chunks)


def outside() -> bool:
    return settings.rerank_mode == "api" and bool(settings.rerank_api_url.strip())


def ask(question: str, texts: list[str], *, url: str, model: str, key: str = "") -> list[float]:
    """The scores an outside service gives, in the order of ``texts``. The higher, the better."""
    def one(start: int) -> list[float]:
        part = [text[:MOST_CHARS] for text in texts[start:start + BATCH]]
        reply = requests.post(f"{url.strip().rstrip('/')}/rerank", headers=services.headers(key), timeout=PATIENCE, verify=settings.ssl_verify,
                              json={"model": model.strip(), "query": question, "documents": part, "top_n": len(part)})
        reply.raise_for_status()
        found = {}
        for result in reply.json()["results"]:
            found[int(result["index"])] = float(result["relevance_score"])
        if set(found) != set(range(len(part))) or not all(map(math.isfinite, found.values())):
            raise ValueError("The service didn't return a score for every passage.")
        return [found[i] for i in range(len(part))]

    with ThreadPoolExecutor(AT_ONCE) as pool:
        return [score for part in pool.map(one, range(0, len(texts), BATCH)) for score in part]


def scores(question: str, texts: list[str], built_in) -> tuple[list[float], bool]:
    """The scores, and whether the built-in model had to stand in for the service.

    ``built_in(question, texts)`` scores them here. Scores only compare to others from the same model."""
    if not texts:
        return [], False
    if not outside():
        return built_in(question, texts), False
    if not services.resting(services.RERANKER):
        try:
            result = ask(question, texts, url=settings.rerank_api_url, model=settings.rerank_api_model, key=settings.rerank_api_key)
            services.worked(services.RERANKER)
            return result, False
        except Exception as error:
            logger.warning("The reranking service failed, using the built-in reranker: %s", error)
            services.failed(services.RERANKER, error)
    return built_in(question, texts), True
