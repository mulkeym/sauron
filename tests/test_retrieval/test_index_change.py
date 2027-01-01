"""Another embedding model takes over while Sauron runs. Nothing may mix the vectors of two models."""
import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from src.admin import settings_catalog as catalog
from src.config import settings
from src.generation import rag_chain
from src.ingestion import embedder
from src.ingestion.queue import IngestQueue, IngestStep
from src.retrieval import index_model, index_opening
from src.retrieval.services import NotAvailable
from tests.test_retrieval.test_index_model import add, graph_file, model, rows, store, vector  # noqa: F401 (fixtures)
from tests.test_workers import until

SIZES = {"old": 8, "new": 12, "third": 16, "same size": 8}


@pytest_asyncio.fixture
async def sauron(store, model, monkeypatch, tmp_path):  # noqa: F811
    """Sauron at work with the model "old". ``model.down`` are models that don't answer, ``model.slow`` lets each call take a while."""
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "settings.json")
    for name, value in {"RETRY": .02, "STEP": .01, "_learned_questions": AsyncMock(), "_documents": AsyncMock(return_value={"north", "south"})}.items():
        monkeypatch.setattr(index_model, name, value)
    for name in catalog.EMBEDDING_FIELDS:
        monkeypatch.setattr(settings, name, getattr(settings, name))  # put back afterwards
    model.down, model.slow, model.asked = set(), 0, []

    def embed(texts, mode="passage", batch_size=0):
        import time
        name = settings.embedding_model_name
        model.asked += [(name, t) for t in texts]
        time.sleep(model.slow)
        if name in model.down:
            raise NotAvailable("off")
        return [vector(name, SIZES[name], t) for t in texts]
    monkeypatch.setattr(embedder, "embed_texts", embed)
    closed = AsyncMock()
    monkeypatch.setattr("src.knowledge.graph_rag.close_lightrag", closed)
    monkeypatch.setattr(index_opening, "_repair_permissions", AsyncMock())
    monkeypatch.setattr(index_opening, "_reconcile_graph", AsyncMock())
    monkeypatch.setattr(index_opening, "_vectors", lambda: store)
    await index_opening.open_index(AsyncMock())
    assert index_model.progress()["state"] == index_model.READY
    model.asked.clear()
    store.closed = closed
    yield store
    await index_opening.stop()


def save(**fields):
    values = catalog.prepare_update(fields)
    catalog.persist_settings(values)
    catalog.apply_live(values)
    return index_opening.change()


def state():
    return index_model.progress()["state"]


def ready():
    return state() == index_model.READY


def all_from(store, name):  # noqa: F811
    found = rows(store)
    return len(found) == 30 and all(len(r["vector"]) == SIZES[name] and r["vector"] == pytest.approx(vector(name, SIZES[name], r["text"]), abs=1e-5) for r in found)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["new", "same size"])
async def test_another_model_takes_over_at_once(sauron, name):
    assert save(embedding_model_name=name)
    assert not ready()
    await until(ready)
    assert settings.embedding_model_name == name and settings.embedding_dimension == SIZES[name]
    assert all_from(sauron, name) and sauron.closed.await_count == 1
    assert not save(embedding_model_name=name) and ready()  # nothing to do


@pytest.mark.asyncio
async def test_the_same_model_at_another_address_needs_no_work(sauron, model):  # noqa: F811
    assert save(embedding_api_url="http://other/v1", embedding_api_key="k")
    await until(ready)
    assert settings.embedding_api_url == "http://other/v1" and settings.embedding_api_key == "k"
    assert len(model.asked) < 15 and all_from(sauron, "old")


@pytest.mark.asyncio
async def test_other_settings_leave_the_index_alone(sauron, model):  # noqa: F811
    assert not save(llm_concurrency="5", embedding_batch_size="7") and ready()
    assert settings.llm_concurrency == 5 and not model.asked


@pytest.mark.asyncio
async def test_files_that_are_being_read_are_finished_with_the_earlier_model(sauron):
    with index_model.used_by("files"):
        save(embedding_model_name="new")
        await asyncio.sleep(.05)
        assert state() == index_model.WAITING and settings.embedding_model_name == "old"
        add(sauron, "late", 3)
        with index_model.question():
            index_model.require_ready()  # questions are answered meanwhile
        waiting = asyncio.create_task(index_model.until_ready())
        await asyncio.sleep(.05)
        assert not waiting.done()  # new files aren't begun
    await until(ready)
    await asyncio.wait_for(waiting, 3)
    found = rows(sauron)
    assert len(found) == 33 and {len(r["vector"]) for r in found} == {12}


@pytest.mark.asyncio
async def test_questions_that_have_begun_are_answered_and_new_ones_are_told_to_wait(sauron):
    with index_model.question():
        save(embedding_model_name="new")
        await until(lambda: state() == index_model.CLOSING)
        index_model.require_ready()  # the one that has begun can still search
        with pytest.raises(NotAvailable, match="another embedding model"):
            with index_model.question():
                pass
        assert settings.embedding_model_name == "old" and all_from(sauron, "old")
    await until(ready)
    assert all_from(sauron, "new")


@pytest.mark.asyncio
async def test_a_mistake_is_corrected_in_the_control_panel_too(sauron, model):  # noqa: F811
    model.down.add("new")
    save(embedding_model_name="new")
    await until(lambda: index_model.progress()["error"])
    with pytest.raises(NotAvailable):
        index_model.require_ready()
    assert save(embedding_model_name="third")
    await until(ready)
    assert all_from(sauron, "third") and settings.embedding_model_name == "third"


@pytest.mark.asyncio
async def test_back_to_the_earlier_model_if_the_new_one_does_not_answer(sauron, model):  # noqa: F811
    model.down.add("new")
    save(embedding_model_name="new")
    await until(lambda: index_model.progress()["error"])
    save(embedding_model_name="old")
    await until(ready)
    assert all_from(sauron, "old")


@pytest.mark.asyncio
async def test_a_change_in_the_middle_of_the_work_starts_it_afresh(sauron, model):  # noqa: F811
    model.slow = .05
    save(embedding_model_name="new")
    await until(lambda: index_model.progress()["done"] >= 10)
    save(embedding_model_name="third")
    model.slow = 0
    await until(ready)
    assert settings.embedding_model_name == "third" and all_from(sauron, "third")
    assert sum(name == "new" for name, _ in model.asked) < 35  # it stopped early


@pytest.mark.asyncio
async def test_taken_back_while_it_waits_nothing_happens(sauron, model):  # noqa: F811
    with index_model.used_by("files"):
        save(embedding_model_name="new")
        await asyncio.sleep(.03)
        save(embedding_model_name="old")
        await until(ready)
    assert not model.asked and settings.embedding_model_name == "old" and not sauron.closed.await_count


@pytest.mark.asyncio
async def test_a_service_that_changed_by_itself_is_noticed_and_dealt_with(sauron, monkeypatch):
    real = embedder.embed_texts
    monkeypatch.setitem(SIZES, "old", 20)  # another model under the same name
    with pytest.raises(NotAvailable, match="20 numbers"):
        await asyncio.to_thread(embedder.embed_queries, ["which router?"])
    await until(lambda: not ready())
    await until(ready)
    assert real and {len(r["vector"]) for r in rows(sauron)} == {20}
    assert len((await asyncio.to_thread(embedder.embed_queries, ["which router?"]))[0]) == 20


@pytest.mark.asyncio
async def test_a_question_counts_as_one_as_long_as_it_runs(sauron, monkeypatch):
    seen = []

    async def answer(**kwargs):
        seen.append(index_model.users("questions"))
        raise RuntimeError("that's enough")
    monkeypatch.setattr(rag_chain, "_agent_query_streamed_bound", answer)
    with pytest.raises(RuntimeError, match="enough"):
        await rag_chain.agent_query("which router?", ["engineering"], None, None)
    assert seen == [1] and index_model.users("questions") == 0


@pytest.mark.asyncio
async def test_a_file_waits_for_the_change_and_counts_while_it_is_read(sauron, monkeypatch):
    queue, seen = IngestQueue(), []

    async def read(job, *stores):
        seen.append((settings.embedding_model_name, index_model.users("files")))
        job.step = IngestStep.COMPLETE
    monkeypatch.setattr(queue, "_process_job", read)
    with index_model.used_by("files"):
        save(embedding_model_name="new")
        await queue.start_worker(None, AsyncMock())
        job = queue.get_job(queue.enqueue("a.pdf", "", ["ops"], "ana"))
        await asyncio.sleep(.05)
        assert not seen and not job.taken  # it can still be taken back
    await until(lambda: seen)
    assert seen == [("new", 1)]
    await until(lambda: not index_model.users("files"))
    await queue.stop_worker()


@pytest.mark.asyncio
async def test_a_file_outside_the_queue_counts_and_is_refused_during_the_change(sauron):
    with index_model.file():
        assert index_model.users("files") == 1
        save(embedding_model_name="new")
        with pytest.raises(NotAvailable, match="another embedding model"):
            with index_model.file():
                pass
        await asyncio.sleep(.05)
        assert state() == index_model.WAITING
    await until(ready)
    with index_model.file():
        pass
    assert not index_model.users("files")


@pytest.mark.asyncio
async def test_the_other_ways_to_store_passages_count_as_files(sauron, monkeypatch, tmp_path):
    from fastapi import HTTPException, UploadFile
    from src.api import routes_figures, routes_ingest
    from src.auth.models import UserContext
    seen = []

    async def work(*args, **kwargs):
        seen.append(index_model.users("files"))
        raise ValueError("enough")
    monkeypatch.setattr(routes_ingest, "ingest_document", work)
    monkeypatch.setattr("src.figures.backfill.backfill_figures", work)
    monkeypatch.setattr(routes_ingest, "_resolve_ingest_groups", AsyncMock(return_value=(["ops"], None)))
    monkeypatch.setattr(routes_ingest, "get_metadata_store", AsyncMock())
    monkeypatch.setattr(routes_figures, "get_metadata_store", AsyncMock())

    def upload():
        import io
        return UploadFile(io.BytesIO(b"some text"), filename="a.txt")
    someone = UserContext(username="ana", groups=["ops"])
    with pytest.raises(ValueError, match="enough"):
        await routes_ingest.ingest_file(upload(), "[]", "", 0, someone)
    with pytest.raises(HTTPException, match="enough"):
        await routes_figures.admin_backfill("doc", upload())
    assert seen == [1, 1]
    index_model.wait_for("questions")
    for call in (lambda: routes_ingest.ingest_file(upload(), "[]", "", 0, someone), lambda: routes_figures.admin_backfill("doc", upload())):
        with pytest.raises((NotAvailable, HTTPException), match="another embedding model"):
            await call()
    assert seen == [1, 1]
    index_model.reset()


async def ask_in_the_playground():
    import json
    from starlette.requests import Request
    from src.admin import routes
    response = await routes.playground_start(Request({"type": "http", "headers": []}), question="which router?", play_user="ops",
                                             mode="full", app_id=0, skip_cache="false")
    query_id = json.loads(response.body)["query_id"]
    await until(lambda: routes._playground_jobs[query_id].get("error"))
    return routes._playground_jobs.pop(query_id)["error"]


async def ask_in_one_piece():
    from src.admin import routes
    return (await routes.playground_query("which router?", "ops")).body.decode()


async def ask_in_a_preview():
    from src.admin import profile_routes
    from src.agent.profiles import AnswerProfile
    config = AnswerProfile(name="General")
    try:
        await profile_routes.run_preview("general", profile_routes.PreviewRequest(config=config, question="which router?", user_groups=["ops"]))
    except Exception as error:
        return str(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [ask_in_the_playground, ask_in_one_piece, ask_in_a_preview])
async def test_questions_in_the_control_panel_count_too(sauron, monkeypatch, ask):
    from unittest.mock import MagicMock
    from src.admin import routes
    from src.api import routes_ingest
    seen, people = [], AsyncMock()
    people.resolve_play_user_groups.return_value = ["ops"]
    people.open_to_everyone.return_value = []
    for module in (routes, routes_ingest):
        monkeypatch.setattr(module, "get_metadata_store", lambda: people)
        monkeypatch.setattr(module, "get_vector_store", MagicMock())
        monkeypatch.setattr(module, "get_schema_registry", MagicMock())
    monkeypatch.setattr("src.audit.activity.record_query_activity", AsyncMock())

    async def work(*args, **kwargs):
        seen.append(index_model.users("questions"))
        raise RuntimeError("that's enough")
    graph = MagicMock(ainvoke=work)
    monkeypatch.setattr("src.retrieval.query_cache.judged_cache_lookup", work)
    monkeypatch.setattr("src.agent.graph.run_agent_with_trace", work)
    monkeypatch.setattr("src.agent.graph.create_agent_graph", lambda *a: graph)
    assert "enough" in await ask() and seen == [1]
    await until(lambda: not index_model.users("questions"))
    index_model.wait_for("questions")
    answer = await ask()
    assert "another embedding model" in answer and "Traceback" not in answer and seen == [1]
    index_model.reset()


@pytest.mark.parametrize("mode, step", [("local", 32), ("api", 256)])
def test_the_built_in_model_works_in_smaller_steps_so_that_one_sees_it_move(monkeypatch, mode, step):
    monkeypatch.setattr(settings, "embedding_mode", mode)
    assert index_model.step() == step
