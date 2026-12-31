"""What Sauron is doing right now, for the top of the control panel's overview."""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, or_, select

from src.audit.activity import ANSWERING_TOOLS, running_questions
from src.audit.statistics import duration
from src.config import settings
from src.db.models import DocumentRecord, QueryActivity
from src.generation import model_health
from src.ingestion.queue import TERMINAL, IngestStep, ingest_queue

CGROUP, MEMINFO = Path("/sys/fs/cgroup"), Path("/proc/meminfo")
GB = 1024 ** 3


def _tile(name, value, note="", *, at=None, tone="", share=None, link=""):
    """``at`` is a time that belongs behind the note, ``share`` a percentage in use."""
    return {"name": name, "value": value, "note": note, "at": at, "tone": tone, "share": share, "link": link}


def _iso(seconds: float | None) -> str | None:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat() if seconds else None


def memory() -> tuple[float, float] | None:
    """Bytes in use and bytes there are: those of the container if it has a limit, else of the machine."""
    def read(name):
        return (CGROUP / name).read_text()
    try:
        if (limit := read("memory.max").strip()) != "max":
            # Files it only keeps because there is room don't count as used.
            spare = next((int(line.split()[1]) for line in read("memory.stat").splitlines() if line.startswith("inactive_file ")), 0)
            return max(0, int(read("memory.current")) - spare), int(limit)
    except (OSError, ValueError):
        pass
    try:
        info = {name: int(rest.split()[0]) * 1024 for name, _, rest in (line.partition(":") for line in MEMINFO.read_text().splitlines()) if rest.split()}
        return info["MemTotal"] - info["MemAvailable"], info["MemTotal"]
    except (OSError, ValueError, KeyError):
        return None


def _model(state) -> dict:
    if state["working"] is None:
        return _tile("Model server", "Being checked")
    if not state["working"]:
        return _tile("Model server", "Not answering", "Since", at=_iso(state["since"]), tone="bad", link="/admin/settings/models")
    return _tile("Model server", "Working", "Last reply" if state["last_answer"] else "No question since the start", at=_iso(state["last_answer"]))


def _search() -> list[dict]:
    """The services that Sauron needs for a search, if it doesn't do that work itself."""
    from src.retrieval import index_model, reranker, services
    tiles, now = [], index_model.progress()
    page = "/admin/settings/models"
    if now["state"] != index_model.READY and now["total"]:
        tiles.append(_tile("Preparing the documents", f"{now['done']:,} of {now['total']:,}", "Vectors for another embedding model",
                           share=round(100 * now["done"] / now["total"]), link=page))
    for name, title, used, instead in (
            (services.EMBEDDING, "Embedding service", settings.embedding_mode == "api", "No questions are possible since"),
            (services.RERANKER, "Reranking service", reranker.outside(), "The built-in one is used since")):
        state = services.state(name)
        if not used:
            continue
        if state["working"] is False:
            tiles.append(_tile(title, "Not answering", instead, at=_iso(state["since"]), tone="bad" if name == services.EMBEDDING else "warn", link=page))
        elif state["working"]:
            tiles.append(_tile(title, "Working", "Last reply", at=_iso(state["last_answer"])))
        else:
            tiles.append(_tile(title, "Not used yet", "No question since the start"))
    return tiles


async def _questions(store) -> dict:
    if running := running_questions():
        return _tile("Questions", f"{len(running)} being answered", ("Longest for " if len(running) > 1 else "For ") + duration(running[0]))
    async with store.session_factory() as session:
        last = (await session.execute(select(func.max(QueryActivity.created_at)).where(
            or_(QueryActivity.source != "mcp", QueryActivity.tool.in_(ANSWERING_TOOLS))))).scalar()
    return _tile("Questions", "None running", "Last one" if last else "None asked yet",
                 at=last.replace(tzinfo=timezone.utc).isoformat() if last else None)


async def _files(store) -> dict:
    jobs = ingest_queue.list_jobs()
    active = [job for job in jobs if job.step not in TERMINAL]
    reading, failed = sum(job.taken for job in active), sum(job.step == IngestStep.FAILED for job in jobs)
    value = ", ".join(f"{n} {what}" for n, what in ((reading, "being read"), (len(active) - reading, "waiting")) if n) or "None waiting"
    if failed:
        return _tile("Files", value, f"{failed} could not be read", tone="warn", link="/admin/queue")
    async with store.session_factory() as session:
        files, passages = (await session.execute(select(func.count(), func.sum(DocumentRecord.chunk_count)).select_from(DocumentRecord))).one()
    return _tile("Files", value, f"{files:,} file{'' if files == 1 else 's'}, {passages or 0:,} passages" if files else "No files yet",
                 link="/admin/queue" if active else "/admin/documents")


def _room() -> list[dict]:
    tiles = []
    if found := memory():
        used, whole = found
        tiles.append(_tile("Memory", f"{used / GB:.1f} of {whole / GB:.1f} GB", share=round(100 * used / whole), tone="warn" if used > .9 * whole else ""))
    folder = Path(settings.lancedb_path).absolute()
    try:
        disk = shutil.disk_usage(next(p for p in (folder, *folder.parents) if p.exists()))
    except OSError:
        return tiles
    return [*tiles, _tile("Disk", f"{disk.free / GB:.1f} GB free", share=round(100 * (1 - disk.free / disk.total)),
                          tone="warn" if disk.free < .1 * disk.total else "")]


async def right_now(store) -> dict:
    state = await model_health.state()
    return {
        "tiles": [_model(state), *_search(), await _questions(store), await _files(store), *_room()],
        "alert": {"last_answer": _iso(state["last_answer"])} if state["working"] is False else None,
    }
