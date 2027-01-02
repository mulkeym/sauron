"""What is saved counts at once. Most of Sauron reads a setting whenever it needs it. The parts here were set up
with the earlier settings, and each of them fits itself to the ones of now. It can be asked at any time."""
import asyncio
import sys

_tasks: set[asyncio.Task] = set()


async def follow(app) -> bool:
    """Call this after settings were saved. Returns whether Sauron is still changing to another embedding model."""
    from src.api.query_jobs import query_queue
    from src.ingestion.queue import ingest_queue
    from src.retrieval import index_opening
    ingest_queue.fit()
    query_queue.fit()
    if graph := sys.modules.get("src.knowledge.graph_rag"):  # otherwise it was never opened
        task = asyncio.create_task(graph.fit())  # can take a while: it waits for the file that is being added
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    if agents := getattr(app.state, "agents", None):
        await agents.fit()
    return index_opening.change()
