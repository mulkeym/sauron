"""The stored vectors and the embedding model belong together.

The vectors of two models can't be compared, not even if they have the same size. So Sauron checks at
every start and after every change whether the index comes from the model that is configured now: it embeds
a few stored passages once more and compares the result to what is stored. If the index comes from another model, all vectors are
computed again from the stored text. No document is read again for that.

The new vectors are collected beside the index, which is replaced in one step when they are complete. After
an interruption the work goes on where it stopped, and the earlier model would still find its own index.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import threading
import time
import zlib
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from src.branding import brand, branded
from src.config import settings
from src.retrieval.services import NotAvailable

logger = logging.getLogger(__name__)

GRAPH = Path("data/lightrag")  # the knowledge graph keeps its own vectors, in the files vdb_*.json
READY, CHECKING, COMPUTING = "ready", "checking", "computing"
WAITING, CLOSING = "waiting", "closing"  # another model was saved: files that are being read finish first, then questions
SAMPLES, SAME = 5, 0.98   # stored texts to compare, and how alike two vectors of one text are at least
SHORT = 1500              # a longer text may have been cut before it was embedded
BATCH = 256               # passages in one step, for a model on another server
RETRY, STEP = 30, .5      # seconds until the next attempt, and between two looks whether something has changed
PROBE = "Sauron keeps this sentence to recognize the embedding model."

_lock = threading.Lock()
_now = {"state": READY, "done": 0, "total": 0, "error": ""}
_users = Counter()


def step() -> int:
    """The model in Sauron needs seconds for a few dozen passages. People want to see that it goes on."""
    return BATCH if settings.embedding_mode == "api" else min(BATCH, 32)


class Changed(Exception):
    """Other settings for the embedding model were saved while the vectors were computed."""


def reset() -> None:
    _set(state=READY, done=0, total=0, error="")


def wait_for(kind: str) -> None:
    """Another model is about to take over. Everything that has begun still works with the earlier one."""
    _set(state={"files": WAITING, "questions": CLOSING}[kind])


@contextmanager
def used_by(kind: str):
    """Around work that needs the same embedding model from its beginning to its end: "files" or "questions"."""
    with _lock:
        _users[kind] += 1
    try:
        yield
    finally:
        with _lock:
            _users[kind] -= 1


def users(kind: str) -> int:
    with _lock:
        return _users[kind]


@contextmanager
def file():
    """Around reading a file outside of the queue, which waits by itself. It isn't begun while the model is changing."""
    require_ready()
    if progress()["state"] != READY:
        raise NotAvailable(f"{brand} is changing to another embedding model. Please try again in a few minutes.")
    with used_by("files"):
        yield


@contextmanager
def question():
    """Around a whole answer. New questions aren't let in when the model is about to change."""
    require_ready()
    if progress()["state"] == CLOSING:
        raise NotAvailable(f"{brand} is changing to another embedding model. Please ask again in a minute.")
    with used_by("questions"):
        yield


def starting() -> None:
    """Nobody may search or store anything until the index was checked."""
    _set(state=CHECKING, done=0, total=0, error="")


def progress() -> dict:
    with _lock:
        return dict(_now)


def _set(**values) -> None:
    with _lock:
        _now.update(values)


def message() -> str:
    """Why the documents can't be searched right now, or nothing."""
    now = progress()
    if now["state"] in (READY, WAITING, CLOSING):
        return ""
    if now["total"]:
        why = f" The embedding service has stopped answering, and {brand} keeps trying." if now["error"] else ""
        return (f"{brand} is preparing its documents for another embedding model. {now['done']:,} of {now['total']:,} "
                f"passages are done.{why} Please ask again later.")
    if now["error"]:
        from src.ingestion.embedder import SERVICE_DOWN
        return branded(SERVICE_DOWN)
    return f"{brand} is checking its documents. Please ask again in a minute."


def require_ready() -> None:
    if text := message():
        raise NotAvailable(text)


async def until_ready() -> None:
    while progress()["state"] != READY:
        await asyncio.sleep(min(RETRY, 2))


# What made the index

def record_path() -> Path:
    return Path(settings.lancedb_path) / "embedding-model.json"


def made_with() -> dict:
    """The model that made the index, as far as known."""
    try:
        return json.loads(record_path().read_text())
    except (OSError, ValueError):
        return {}


def _configured() -> dict:
    from src.ingestion.embedder import _get_prefixes
    return {"mode": settings.embedding_mode, "model": settings.embedding_model_name, "passage_prefix": _get_prefixes()["passage"]}


def _embed(texts: list[str]) -> np.ndarray:
    from src.admin.settings_catalog import newer_embedding
    from src.ingestion import embedder
    if newer_embedding():
        raise Changed
    return np.array(embedder.embed_texts(texts, "passage"), np.float32)


def _alike(texts: list[str], stored: np.ndarray) -> bool:
    if not texts:
        return True
    fresh = _embed(texts)
    if fresh.shape != stored.shape:
        return False
    size = np.linalg.norm(fresh, axis=1) * np.linalg.norm(stored, axis=1)
    return bool(np.mean((fresh * stored).sum(axis=1) >= SAME * size) > .5)


def _open(name: str):
    import lancedb
    db = lancedb.connect(settings.lancedb_path)
    return db.open_table(name) if name in db.table_names() else None


def _index_fits(size: int) -> bool:
    table = _open(settings.lancedb_table_name)
    if table is None:
        return True
    if table.schema.field("vector").type.list_size != size:
        return False
    rows = table.search().where(f"length(text) < {SHORT}").select(["text", "vector"]).limit(SAMPLES).to_list()
    return _alike([r["text"] for r in rows], np.array([r["vector"] for r in rows], np.float32))


def _graph_files() -> list[Path]:
    return sorted(GRAPH.glob("vdb_*.json"))


def _graph_file_fits(path: Path, size: int) -> bool:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["embedding_dim"] != size:
        return False
    matrix = np.frombuffer(base64.b64decode(data["matrix"]), np.float32).reshape(-1, size)
    rows = [i for i, row in enumerate(data["data"]) if row.get("content") and len(row["content"]) < SHORT][:SAMPLES]
    return _alike([data["data"][i]["content"] for i in rows], matrix[rows])


def _forget_attempt() -> None:
    shutil.rmtree(_attempt(), ignore_errors=True)


def _attempt() -> Path:
    """Where new vectors are collected: files with the IDs of some passages and their vectors."""
    return Path(settings.lancedb_path) / "next-vectors"


def fits() -> bool:
    """Whether the index comes from the model that is configured now."""
    known, configured = made_with(), _configured()
    if known and settings.embedding_mode == "local" and {**known, "size": 0} == {**configured, "size": 0}:
        settings.embedding_dimension = known["size"]  # a built-in model can't change by itself, so it needn't be loaded
        return True
    size = settings.embedding_dimension = _embed([PROBE]).shape[1]
    if not _index_fits(size) or not all(_graph_file_fits(path, size) for path in _graph_files()):
        return False
    _forget_attempt()
    _remember(size)
    return True


def _remember(size: int) -> None:
    path = record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace(path, json.dumps({**_configured(), "size": size}))


def _replace(path: Path, text: str) -> None:
    new = path.with_name(path.name + ".new")
    new.write_text(text, encoding="utf-8")
    os.replace(new, path)


# Computing the vectors again

def recompute(store) -> None:
    """Compute every stored vector with the model that is configured now."""
    from src.retrieval import query_cache
    size = settings.embedding_dimension = _embed([PROBE]).shape[1]
    if not _index_fits(size):
        _recompute_index(store, size)
    for path in _graph_files():
        if not _graph_file_fits(path, size):
            _recompute_graph_file(path, size)
    if _open("query_cache") is not None:
        store.db.drop_table("query_cache")  # it finds earlier answers by the vector of their question
    query_cache._cache_table = None
    _forget_attempt()
    _remember(size)


def _recompute_index(store, size: int) -> None:
    import pyarrow as pa
    folder, probe = _attempt(), _attempt() / "probe.npy"
    if folder.exists() and not (probe.exists() and _alike([PROBE], np.load(probe))):
        _forget_attempt()  # with yet another model
    if not folder.exists():
        folder.mkdir(parents=True)
        np.save(probe, _embed([PROBE]))
    parts = [_read(path) for path in sorted(folder.glob("*.arrow"))]
    table = _open(settings.lancedb_table_name)
    done = {row_id for part in parts for row_id in part["id"].to_pylist()}
    _set(state=COMPUTING, done=len(done), total=table.count_rows())
    passages = table.search().select(["id", "text"]).limit(None).to_arrow()
    missing = [i for i, row_id in enumerate(passages["id"].to_pylist()) if row_id not in done]
    many = step()
    for start in range(0, len(missing), many):
        some = passages.take(missing[start:start + many])
        vectors = pa.FixedSizeListArray.from_arrays(pa.array(_embed(some["text"].to_pylist()).ravel()), size)
        path = folder / f"{len(parts):06d}.arrow"
        _write(path, pa.table({"id": some["id"].combine_chunks(), "vector": vectors}))
        parts.append(_read(path))
        _set(done=progress()["done"] + len(some), error="")
    del passages

    # Everything but the vectors is taken from the index as it is now. Permissions may have changed meanwhile.
    record_path().unlink(missing_ok=True)
    table = _open(settings.lancedb_table_name)
    names = table.schema.names
    kind = table.schema.set(names.index("vector"), pa.field("vector", pa.list_(pa.float32(), size)))
    current = table.search().select([n for n in names if n != "vector"]).limit(None).to_arrow()
    computed = pa.concat_tables(parts) if parts else pa.table({"id": pa.array([], pa.string()), "vector": pa.array([], kind.field("vector").type)})
    place = {row_id: i for i, row_id in enumerate(computed["id"].to_pylist())}

    def batches():  # must not call LanceDB, which is waiting for this
        for start in range(0, len(current), 1000):
            part = current.slice(start, 1000)
            vectors = pa.concat_arrays([computed["vector"].slice(place[row_id], 1).combine_chunks() for row_id in part["id"].to_pylist()])
            columns = [vectors if name == "vector" else part[name].combine_chunks() for name in names]
            yield pa.RecordBatch.from_arrays([c.cast(kind.field(n).type) for n, c in zip(names, columns)], schema=kind)

    store.db.create_table(settings.lancedb_table_name, data=batches() if len(current) else None, schema=kind, mode="overwrite")
    store._table = None
    logger.info("Computed the vectors of %d passages again, for %s", len(current), settings.embedding_model_name)


def _write(path: Path, table) -> None:
    import pyarrow as pa
    new = path.with_suffix(".new")
    with pa.OSFile(str(new), "wb") as file, pa.ipc.new_file(file, table.schema) as writer:
        writer.write_table(table)
    os.replace(new, path)


def _read(path: Path):
    """The file, left on the disk until a vector in it is needed."""
    import pyarrow as pa
    return pa.ipc.open_file(pa.memory_map(str(path))).read_all()


def _recompute_graph_file(path: Path, size: int) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data["data"]
    before = progress()
    _set(state=COMPUTING, total=before["total"] + len(rows))
    matrix = np.zeros((len(rows), size), np.float32)
    many = step()
    for start in range(0, len(rows), many):
        part = rows[start:start + many]
        vectors = _embed([row.get("content") or row.get("entity_name") or PROBE for row in part])
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
        matrix[start:start + len(part)] = vectors
        for row, vector in zip(part, vectors):
            row["vector"] = base64.b64encode(zlib.compress(vector.astype(np.float16).tobytes())).decode()
        _set(done=before["done"] + start + len(part), error="")
    record_path().unlink(missing_ok=True)
    data["embedding_dim"], data["matrix"] = size, base64.b64encode(matrix.tobytes()).decode()
    _replace(path, json.dumps(data, ensure_ascii=False))


async def _learned_questions(metadata_store) -> None:
    """Earlier questions tell which documents helped. They are found by their vectors too."""
    from sqlalchemy import select, update
    from src.db.models import QueryFeedback
    from src.ingestion import embedder
    async with metadata_store.session_factory() as session:
        asked = (await session.execute(select(QueryFeedback.query_text).distinct())).scalars().all()
        many = step()
        for start in range(0, len(asked), many):
            part = asked[start:start + many]
            vectors = await asyncio.to_thread(embedder.embed_texts, part, "query")
            for text, vector in zip(part, vectors):
                await session.execute(update(QueryFeedback).where(QueryFeedback.query_text == text)
                                      .values(query_vector_blob=np.array(vector, np.float32).tobytes()))
        await session.commit()


async def _documents(metadata_store) -> set[str]:
    return {doc.doc_id for doc in await metadata_store.list_documents()}


async def prepare(store, metadata_store, opened) -> None:
    """Make the index fit the model. ``opened()`` runs before the first question is let in.
    If the model doesn't answer, this tries again until it does, or until another one was saved."""
    from src.admin.settings_catalog import newer_embedding, take_over_embedding
    existed = None
    while True:
        if take_over_embedding():
            starting()
        try:
            if not await asyncio.to_thread(fits):
                logger.warning("The index comes from another embedding model. Computing its vectors again.")
                existed = existed or await _documents(metadata_store)
                await asyncio.to_thread(recompute, store)
                await _learned_questions(metadata_store)
                for doc_id in existed - await _documents(metadata_store):  # deleted while the index was being replaced
                    await asyncio.to_thread(store.delete_by_doc_id, doc_id)
        except Changed:
            continue
        except Exception as error:
            logger.warning("The index can't be prepared for the embedding model yet: %s", error)
            _set(error=str(error.__cause__ or error)[:300])
            until = time.monotonic() + RETRY
            while time.monotonic() < until and not newer_embedding():
                await asyncio.sleep(min(STEP, RETRY))
            continue
        await opened()
        if not newer_embedding():
            return reset()
