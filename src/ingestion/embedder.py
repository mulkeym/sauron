import logging
import math
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import requests

from src.branding import brand, branded
from src.config import settings

logger = logging.getLogger(__name__)

# What an embedding model expects in front of a question and of a passage, by words in its name.
MODEL_PREFIXES = {
    "nomic": {"passage": "search_document: ", "query": "search_query: "},
    "e5": {"passage": "passage: ", "query": "query: "},
    "nemotron": {"passage": "passage: ", "query": "query: "},
    "default": {"passage": "", "query": ""},
}
# About how many characters it takes, at four per token of English text. Tables have about two per token.
MODEL_CHARS = {
    "nomic": 8000,      # 8,192 tokens
    "e5": 1800,         # 512 tokens
    "nemotron": 16000,  # 8,192 tokens
    "default": 2000,
}
API_BATCH, API_AT_ONCE = 16, 4
SERVICE_DOWN = ("Sauron can't search the documents right now, because the embedding service doesn't answer. "
                "Please try again later. If it stays like this, tell the administrator.")


def model_family(model: str = "") -> str:
    model = (model or settings.embedding_model_name).lower()
    return next((name for name in MODEL_PREFIXES if name in model), "default")


def _get_prefixes() -> dict:
    """What stands in front of a question and of a passage: the settings, or what the model's name says."""
    usual = MODEL_PREFIXES[model_family()]
    return {"passage": settings.embedding_passage_prefix or usual["passage"],
            "query": settings.embedding_query_prefix or usual["query"]}


def ask_service(texts: list[str], *, url: str, model: str, key: str = "", patience: float = 120) -> list[list[float]]:
    """The vectors an outside service gives, in the order of ``texts``."""
    from src.retrieval.services import headers
    resp = requests.post(
        f"{url.strip().rstrip('/')}/embeddings", json={"model": model, "input": texts},
        headers=headers(key), timeout=(5, patience), verify=settings.ssl_verify,
    )
    resp.raise_for_status()
    vectors = [item["embedding"] for item in sorted(resp.json()["data"], key=lambda item: item.get("index", 0))]
    if len(vectors) != len(texts) or not all(vector and all(map(math.isfinite, vector)) for vector in vectors):
        raise ValueError("The service didn't return a vector for every text.")
    return vectors


def _ask_service(texts: list[str]) -> list[list[float]]:
    return ask_service(texts, url=settings.embedding_api_url, model=settings.embedding_model_name, key=settings.embedding_api_key)


def _embed_batch(texts: list[str]) -> list[list[float]]:
    """One request. If the service refuses it, each text is sent alone, and a refused text is shortened."""
    try:
        return _ask_service(texts)
    except (requests.HTTPError, ValueError, KeyError, TypeError) as error:
        if len(texts) > 1:
            logger.warning("The embedding service refused %d texts together, sending them one by one: %s", len(texts), error)
            return [_embed_batch([text])[0] for text in texts]
        refused = getattr(getattr(error, "response", None), "status_code", None) in (400, 413, 422)
        if refused and len(texts[0]) > 1000:
            logger.warning("The embedding service refused a text of %d characters, trying its first half", len(texts[0]))
            return _embed_batch([texts[0][:len(texts[0]) // 2]])
        raise


def _embed_via_api(texts: list[str]) -> list[list[float]]:
    """Call an OpenAI-compatible /v1/embeddings endpoint in batches."""
    from src.retrieval import services
    batches = [texts[i:i + API_BATCH] for i in range(0, len(texts), API_BATCH)]
    try:
        if len(batches) == 1:
            found = [_embed_batch(batches[0])]
        else:
            with ThreadPoolExecutor(API_AT_ONCE) as pool:
                found = list(pool.map(_embed_batch, batches))
    except Exception as error:
        logger.error("The embedding service failed: %s", error)
        services.failed(services.EMBEDDING, error)
        raise services.NotAvailable(branded(SERVICE_DOWN)) from error
    services.worked(services.EMBEDDING)
    return [vector for batch in found for vector in batch]


@lru_cache(maxsize=1)
def _get_local_model():
    """Load and cache the local embedding model (CPU-only, no GPU required)."""
    import os
    from src.ingestion.embedding_model import load_embedding_model

    # Apply explicit, container-aware worker thread settings
    import torch
    from src.ingestion.embedding_isolation import effective_cpu_threads
    cores, interop = effective_cpu_threads()
    torch.set_num_threads(cores)
    try:
        torch.set_num_interop_threads(interop)
    except RuntimeError:
        pass  # already set or parallel work started
    logger.info(f"CPU threading: {cores} intra-op, {interop} inter-op")

    # Prefer baked HF cache (image build). Offline / local_files_only avoids
    # runtime downloads of nomic-ai/* (and nomic-bert-2048 remote code).
    offline = os.environ.get("HF_HUB_OFFLINE", "").strip() in ("1", "true", "True")
    offline = offline or os.environ.get("TRANSFORMERS_OFFLINE", "").strip() in ("1", "true", "True")
    logger.info(
        f"Loading local embedding model: {settings.embedding_model_name} on cpu "
        f"(local_files_only={offline})"
    )
    model = load_embedding_model(settings.embedding_model_name, local_files_only=offline)
    dim = model.get_embedding_dimension() if hasattr(model, 'get_embedding_dimension') else model.get_sentence_embedding_dimension()
    logger.info(f"Model loaded: {dim} dimensions on cpu")
    return model


def _embed_via_local_direct(texts: list[str], batch_size: int = 0):
    """Embed in the dedicated child process using sentence-transformers."""
    import numpy as np
    if batch_size == 0:
        batch_size = settings.embedding_batch_size

    model = _get_local_model()
    embeddings: np.ndarray = model.encode(texts, batch_size=batch_size, show_progress_bar=False)
    return embeddings


def _embed_via_local(texts: list[str], batch_size: int = 0) -> list[list[float]]:
    """Keep PyTorch and the local model out of the API process."""
    from src.ingestion.embedding_isolation import embed_local_in_worker
    return embed_local_in_worker(texts, batch_size or settings.embedding_batch_size)


def _get_max_embed_chars() -> int:
    return settings.embedding_max_chars or MODEL_CHARS[model_family()]


def _truncate_for_embedding(texts: list[str]) -> list[str]:
    """Truncate texts to fit within the embedding model's token limit."""
    max_chars = _get_max_embed_chars()
    return [t[:max_chars] if len(t) > max_chars else t for t in texts]


def embed_texts(
    texts: list[str],
    mode: str = "passage",
    batch_size: int = 0,
) -> list[list[float]]:
    if not texts:
        return []

    prefixes = _get_prefixes()
    prefix = prefixes.get(mode, prefixes.get("passage", ""))
    prefixed = [f"{prefix}{t}" for t in texts]
    prefixed = _truncate_for_embedding(prefixed)

    if settings.embedding_mode == "api":
        return _embed_via_api(prefixed)
    else:
        return _embed_via_local(prefixed, batch_size=batch_size)


def embed_query(query: str) -> list[float]:
    return embed_queries([query])[0]


def embed_queries(queries: list[str]) -> list[list[float]]:
    from src.retrieval import index_model, services
    index_model.require_ready()
    vectors = embed_texts(queries, mode="query")
    for vector in vectors:
        if settings.embedding_mode == "api" and settings.embedding_dimension not in (0, len(vector)):
            from src.retrieval import index_opening
            index_opening.check_again()
            raise services.NotAvailable(
                f"The embedding service now returns {len(vector)} numbers for a text, but the documents were stored with "
                f"{settings.embedding_dimension}. {brand} is adapting to that. Please ask again later.")
    return vectors
