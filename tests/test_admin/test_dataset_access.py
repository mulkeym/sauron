"""A dataset decides who can use its documents, passages and tables, all at once."""
import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text

from src.config import settings
from src.datasets import service
from src.db.metadata import MetadataStore
from src.db.schema_registry import ColumnSchema, SchemaRegistry, TableSchema
from src.ingestion.tabular_store import DUCKDB_DATABASE, duckdb_table_name
from src.retrieval.models import ChunkMetadata
from src.retrieval.vector_store import VectorStore

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def library(tmp_path, monkeypatch):
    """A dataset shared with "ops": two documents that follow it, and one of its own ("legal")."""
    monkeypatch.setattr(settings, "lancedb_path", str(tmp_path / "vectors"))
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    monkeypatch.setattr(service, "_lock", asyncio.Lock())  # each test has its own event loop
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/metadata.db")
    await store.init()
    lib = SimpleNamespace(store=store, vectors=VectorStore(), registry=SchemaRegistry())
    lib.dataset = await store.add_dataset("WAN", "wan", default_acl_groups=["ops"])
    lib.other = await store.add_dataset("Lab", "lab", default_acl_groups=["lab"])

    async def add(doc_id, groups, dataset=lib.dataset.id, tables=0, **kwargs):
        await store.add_document(doc_id, f"{doc_id}.pdf", "pdf", groups, 1, "tester", dataset_id=dataset, **kwargs)
        lib.vectors.upsert([f"About {doc_id}"], [[1., 0., 0.]], [ChunkMetadata(
            doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=0, start_char=0, acl_groups=groups)])
        for i in range(tables):
            schema = TableSchema(DUCKDB_DATABASE, duckdb_table_name(doc_id, f"page1_table{i + 1}"),
                                 [ColumnSchema("a", "TEXT")], acl_groups=list(groups))
            await store.save_schema(schema)
            lib.registry.register(schema)
    lib.add = add
    await add("a-1", ["ops"], tables=2)
    await add("a-2", ["ops"])
    await add("b-1", ["legal"], tables=1)
    await add("elsewhere", ["ops"], dataset=lib.other.id, tables=1)

    def finds(*groups):
        return {c.metadata.doc_id for c in lib.vectors.search([1., 0., 0.], list(groups))}
    lib.finds = finds

    async def groups_of(doc_id):
        """Every place that keeps a document's groups. They must agree."""
        doc = await store.get_document(doc_id)
        prefix = duckdb_table_name(doc_id, "")
        rows = lib.vectors.table.search().where(f"doc_id = '{doc_id}'").select(["acl_groups"]).to_list()
        kept = {tuple(sorted(doc.acl_groups))} | {tuple(sorted(r["acl_groups"])) for r in rows}
        kept |= {tuple(sorted(s.acl_groups)) for s in await store.load_all_schemas() if s.table.startswith(prefix)}
        kept |= {tuple(sorted(s.acl_groups)) for s in lib.registry._schemas.values() if s.table.startswith(prefix)}
        assert len(kept) == 1, kept
        return list(kept.pop())
    lib.groups_of = groups_of

    async def save(groups=("ops",), active=True, **kwargs):
        ds = await store.get_dataset(lib.dataset.id)
        return await service.save_dataset(store, lib.vectors, lib.registry, ds.id, name=kwargs.pop("name", ds.name),
                                          description=ds.description, groups=list(groups), active=active, **kwargs)
    lib.save = save
    yield lib
    await store.engine.dispose()


async def test_saving_groups_reaches_documents_passages_and_tables(library):
    plan = await library.save(["engineering"])
    assert await library.groups_of("a-1") == await library.groups_of("a-2") == ["engineering"]
    assert library.finds("engineering") == {"a-1", "a-2"}
    assert library.finds("ops") == {"elsewhere"}, "Other datasets stay as they were"
    assert (await library.store.get_dataset(library.dataset.id)).default_acl_groups == ["engineering"]
    assert service.effects(plan) == ["engineering gains access to 2 documents and 2 tables.",
                                     "ops loses access to 2 documents and 2 tables."]


async def test_a_document_with_its_own_groups_is_left_alone_unless_asked(library):
    assert (await library.store.get_document("b-1")).own_groups
    plan = await library.save(["engineering"])
    assert await library.groups_of("b-1") == ["legal"]
    assert [d.doc_id for d in plan.own] == ["b-1"]
    # Even when the dataset comes to match it, it stays separate.
    await library.save(["legal"])
    await library.save(["everyone"])
    assert await library.groups_of("b-1") == ["legal"]
    await library.save(["everyone"], include_own=True)
    assert await library.groups_of("b-1") == ["everyone"]
    assert not (await library.store.get_document("b-1")).own_groups


async def test_the_preview_changes_nothing(library):
    plan = await service.plan_dataset(library.store, library.dataset, ["engineering"])
    assert len(service.effects(plan)) == 2
    assert await library.groups_of("a-1") == ["ops"]


async def test_tables_that_differ_from_their_document_are_fixed_by_saving(library):
    for schema in [s for s in library.registry._schemas.values() if "b_1" in s.table]:
        schema.acl_groups = ["ops"]
        await library.store.save_schema(schema)
    plan = await service.plan_dataset(library.store, library.dataset, ["ops"])
    assert service.effects(plan) == ["legal gains access to 1 table.", "ops loses access to 1 table."]
    await library.save(["ops"])
    assert await library.groups_of("b-1") == ["legal"]


@pytest.mark.parametrize("fails", ["narrow", "database", "widen"])
async def test_a_failed_save_never_leaves_access_that_was_taken_away(library, monkeypatch, fails):
    real, calls = library.vectors.synchronize_document_acl, []

    def index(ids, groups):
        calls.append(groups)
        if (fails == "narrow" and not groups) or (fails == "widen" and "engineering" in groups):
            raise OSError("disk full")
        return real(ids, groups)
    monkeypatch.setattr(library.vectors, "synchronize_document_acl", index)
    if fails == "database":
        monkeypatch.setattr(service, "_write_tables", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        await library.save(["engineering"])
    monkeypatch.undo()
    saved = (await library.store.get_document("a-1")).acl_groups
    assert saved == (["engineering"] if fails == "widen" else ["ops"])
    if fails == "widen":
        assert library.finds("ops") == {"elsewhere"}
    # Saving again finishes the job.
    await library.save(["engineering"])
    assert library.finds("engineering") == {"a-1", "a-2"} and library.finds("ops") == {"elsewhere"}


async def test_nobody_is_allowed_when_every_group_is_removed(library):
    await library.save([])
    assert await library.groups_of("a-1") == []
    assert library.finds("ops") == {"elsewhere"}


async def test_names_must_be_present_and_unique(library):
    with pytest.raises(service.DatasetError, match="already called"):
        await library.save(name="Lab")
    with pytest.raises(service.DatasetError, match="name"):
        await library.save(name="  ")
    await library.save(name="WAN docs")
    assert (await library.store.get_dataset(library.dataset.id)).name == "WAN docs"


async def test_group_names_are_checked():
    assert service.clean_groups([" ops ", "ops", "", "field team"]) == ["ops", "field team"]
    for bad in ("a,b", "ALL"):
        with pytest.raises(service.DatasetError):
            service.clean_groups([bad])
    assert service.clean_groups(["ALL"], present=["ALL"]) == ["ALL"]


async def test_one_document_can_get_its_own_groups_and_follow_again(library):
    change = lambda groups: service.set_document(library.store, library.vectors, library.registry, "a-1", groups=groups)  # noqa: E731
    await change(["legal"])
    assert await library.groups_of("a-1") == ["legal"]
    assert (await library.store.get_document("a-1")).own_groups
    await change(None)
    assert await library.groups_of("a-1") == ["ops"]
    assert not (await library.store.get_document("a-1")).own_groups
    with pytest.raises(LookupError):
        await service.set_document(library.store, library.vectors, library.registry, "missing", groups=["x"])


async def test_moving_a_document(library):
    move = lambda doc, ds, keep: service.move_document(library.store, library.vectors, library.registry, doc, ds, keep)  # noqa: E731
    await move("a-1", library.other.id, False)
    assert await library.groups_of("a-1") == ["lab"]
    await move("a-2", library.other.id, True)
    doc = await library.store.get_document("a-2")
    assert (doc.dataset_id, doc.acl_groups, doc.own_groups) == (library.other.id, ["ops"], True)
    await move("a-1", 0, False)
    doc = await library.store.get_document("a-1")
    assert (doc.dataset_id, doc.acl_groups, doc.own_groups) == (0, ["lab"], False), "Leaving a dataset changes no access"
    with pytest.raises(LookupError):
        await move("a-1", 999, True)


async def load(library, doc_id, started_with, inherited, dataset=None, **fields):
    """What loading a document leaves behind, and then its last step."""
    library.vectors.upsert([f"About {doc_id}"], [[1., 0., 0.]], [ChunkMetadata(
        doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=0, start_char=0, acl_groups=started_with)])
    schema = TableSchema(DUCKDB_DATABASE, duckdb_table_name(doc_id, "page1_table1"), [ColumnSchema("a", "TEXT")], acl_groups=list(started_with))
    await library.store.save_schema(schema)
    library.registry.register(schema)
    return await service.record_document(
        library.store, library.vectors, library.registry, doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_count=1,
        uploaded_by="t", acl_groups=started_with, inherited=inherited, dataset_id=library.dataset.id if dataset is None else dataset, **fields)


async def test_a_document_that_finishes_loading_after_a_change_gets_the_new_groups(library, monkeypatch):
    await library.save(["engineering"])
    added, add = [], library.store.add_document

    async def watch(**fields):
        # By the time anyone can find the document, nothing of it has the old groups.
        rows = library.vectors.table.search().where(f"doc_id = '{fields['doc_id']}'").select(["acl_groups"]).to_list()
        tables = [t for t in await library.store.load_all_schemas() if t.table.startswith(duckdb_table_name(fields["doc_id"], ""))]
        added.append((fields["acl_groups"], [list(r["acl_groups"]) for r in rows], [t.acl_groups for t in tables]))
        return await add(**fields)
    monkeypatch.setattr(library.store, "add_document", watch)
    await load(library, "late", ["ops"], inherited=["ops"])
    assert added == [(["engineering"], [["engineering"]], [["engineering"]])]
    assert await library.groups_of("late") == ["engineering"]
    assert not (await library.store.get_document("late")).own_groups
    await load(library, "late-own", ["legal"], inherited=None)
    assert await library.groups_of("late-own") == ["legal"]
    assert (await library.store.get_document("late-own")).own_groups
    await load(library, "loose", ["legal"], inherited=None, dataset=0)
    assert not (await library.store.get_document("loose")).own_groups


async def test_a_document_waits_for_a_change_that_is_being_saved(library):
    """Whichever goes first, the document ends up with the new groups."""
    await asyncio.gather(library.save(["engineering"]), load(library, "late", ["ops"], inherited=["ops"]))
    assert await library.groups_of("late") == ["engineering"]


async def test_a_dataset_without_groups_does_not_decide_yet(library):
    """Documents can be added first. They keep their category's groups until the dataset has some."""
    empty = await library.store.add_dataset("New", "new")
    await load(library, "early", [], inherited=[], dataset=empty.id)
    await load(library, "by-category", ["finance"], inherited=[], dataset=empty.id)

    async def save(groups):
        return await service.save_dataset(library.store, library.vectors, library.registry, empty.id,
                                          name="Renamed", description="", groups=groups, active=True)
    assert not service.effects(await save([]))
    assert await library.groups_of("by-category") == ["finance"], "Renaming it takes nothing away"
    await save(["ops"])
    assert await library.groups_of("early") == await library.groups_of("by-category") == ["ops"]
    await save([])
    assert await library.groups_of("early") == [], "Removing the last group does"


@pytest.mark.parametrize("groups, inherited", [([], ["ops"]), (["ops"], ["ops"]), (["legal"], None), (["ops", "legal"], None)])
async def test_a_new_document_follows_its_dataset_unless_it_was_given_other_groups(library, groups, inherited):
    assert service.inherited_groups(library.dataset, groups) == inherited
    assert service.inherited_groups(None, groups) is None


async def test_removing_every_group_reaches_a_document_that_is_still_loading(library):
    await library.save([])
    await load(library, "late", ["ops"], inherited=["ops"])
    assert await library.groups_of("late") == []


async def test_a_form_that_was_opened_before_another_change_is_refused(library):
    """Otherwise saving something else would give back access that was just taken away."""
    dataset, doc = await library.store.get_dataset(library.dataset.id), await library.store.get_document("a-1")
    await library.save(["engineering"])
    with pytest.raises(service.Outdated):
        await service.save_dataset(library.store, library.vectors, library.registry, dataset.id, name="WAN", description="",
                                   groups=["ops"], active=True, seen=service.version(dataset))
    with pytest.raises(service.Outdated):
        await service.set_document(library.store, library.vectors, library.registry, "a-1", groups=["ops"],
                                   seen=service.version(doc), category="guides")
    assert await library.groups_of("a-1") == ["engineering"]
    doc = await library.store.get_document("a-1")
    await service.set_document(library.store, library.vectors, library.registry, "a-1", groups=["ops"], seen=service.version(doc))
    assert await library.groups_of("a-1") == ["ops"]


async def test_a_save_that_stopped_halfway_can_be_repeated_from_the_same_form(library, monkeypatch):
    dataset, doc = await library.store.get_dataset(library.dataset.id), await library.store.get_document("b-1")
    original, calls = library.vectors.synchronize_document_acl, []

    def fails_at_the_end(ids, groups):
        calls.append(groups)
        if len(calls) % 2 == 0:
            raise OSError("disk full")
        return original(ids, groups)

    async def save():
        await service.save_dataset(library.store, library.vectors, library.registry, dataset.id, name="WAN", description="",
                                   groups=["engineering"], active=True, seen=service.version(dataset))

    async def share():
        await service.set_document(library.store, library.vectors, library.registry, "b-1", groups=["hr"], seen=service.version(doc))
    for change, doc_id, expected in ((save, "a-1", ["engineering"]), (share, "b-1", ["hr"])):
        monkeypatch.setattr(library.vectors, "synchronize_document_acl", fails_at_the_end)
        with pytest.raises(OSError):
            await change()
        monkeypatch.setattr(library.vectors, "synchronize_document_acl", original)
        await change()
        assert await library.groups_of(doc_id) == expected


async def test_passages_written_by_another_job_get_the_documents_groups(library):
    library.vectors.upsert(["More"], [[1., 0., 0.]], [ChunkMetadata(
        doc_id="a-1", filename="a-1.pdf", doc_type="pdf", chunk_index=1, start_char=0, acl_groups=["former"])])
    await service.align_passages(library.store, library.vectors, "a-1")
    assert await library.groups_of("a-1") == ["ops"]


async def test_an_upgrade_that_was_interrupted_is_finished_at_the_next_start(library):
    async with library.store.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE documents DROP COLUMN own_groups"))
        await conn.execute(text("ALTER TABLE documents ADD COLUMN own_groups BOOLEAN"))
    await library.store.init()
    assert {d.doc_id: d.own_groups for d in await library.store.list_documents()} == {
        "a-1": False, "a-2": False, "b-1": True, "elsewhere": True}


async def test_a_document_taken_out_of_its_dataset_stays_out(library):
    """Databases from before datasets had another name kept the old number next to the new one."""
    async with library.store.engine.begin() as conn:
        await conn.execute(text(f"UPDATE documents SET application_id = {library.dataset.id} WHERE doc_id IN ('a-1', 'a-2')"))
        await conn.execute(text("UPDATE documents SET dataset_id = 0 WHERE doc_id = 'a-2'"))
    await library.store.init()
    assert (await library.store.get_document("a-2")).dataset_id == library.dataset.id, "Carried over once"
    for doc_id in ("a-1", "a-2"):
        await service.move_document(library.store, library.vectors, library.registry, doc_id, 0, True)
    await library.store.init()
    assert [(await library.store.get_document(d)).dataset_id for d in ("a-1", "a-2")] == [0, 0]


async def test_connectors_with_the_datasets_groups_follow_it(library):
    store, ds = library.store, library.dataset.id
    same = await store.add_web_connector(name="s", base_url="https://a.example", dataset_id=ds, acl_groups=["ops"])
    own = await store.add_web_connector(name="o", base_url="https://b.example", dataset_id=ds, acl_groups=["legal"])
    await library.save(["engineering"])
    assert (await store.get_web_connector(same.id)).acl_groups == []
    assert (await store.get_web_connector(own.id)).acl_groups == ["legal"]


async def test_an_older_database_keeps_everyones_access(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path}/old.db"
    store = MetadataStore(url)
    await store.init()
    ds = await store.add_dataset("WAN", "wan", default_acl_groups=["ops", "field"])
    await store.add_document("same", "s.pdf", "pdf", ["field", "ops"], 1, "t", dataset_id=ds.id)
    await store.add_document("own", "o.pdf", "pdf", ["legal"], 1, "t", dataset_id=ds.id)
    await store.add_document("loose", "l.pdf", "pdf", ["legal"], 1, "t")
    async with store.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE documents DROP COLUMN own_groups"))
    await store.init()
    assert {d.doc_id: (d.own_groups, d.acl_groups) for d in await store.list_documents()} == {
        "same": (False, ["field", "ops"]), "own": (True, ["legal"]), "loose": (False, ["legal"])}
    # It is worked out once. Later starts keep what people chose.
    await store.update_document("own", own_groups=False)
    await store.init()
    assert not (await store.get_document("own")).own_groups
    await store.engine.dispose()


async def test_two_saves_at_once_do_not_mix(library):
    await asyncio.gather(library.save(["one"]), library.save(["two"]))
    assert (await library.groups_of("a-1")) == (await library.groups_of("a-2"))
    assert (await library.store.get_dataset(library.dataset.id)).default_acl_groups == await library.groups_of("a-1")


# --- Off means off ---

async def test_documents_of_a_dataset_that_is_off_are_not_usable(library, monkeypatch):
    from src.retrieval.query_scope import resolve_query_scope
    store = library.store
    before = await resolve_query_scope(["ops"], store)
    assert set(before.doc_ids) == {"a-1", "a-2", "elsewhere"}
    plan = await library.save(active=False)
    assert service.effects(plan) == []
    for groups, expected in ((["ops"], {"elsewhere"}), (["legal"], set()), (["ALL"], {"elsewhere"})):
        assert {d.doc_id for d in await store.list_documents(groups)} == expected
        scope = await resolve_query_scope(groups, store)
        assert set(scope.doc_ids) == expected
    assert scope.revision != before.revision, "Saved answers from before must not be used"
    assert len(await store.list_documents()) == 4, "Administrators still see everything"
    await library.save(active=True)
    assert {d.doc_id for d in await store.list_documents(["ops"])} == {"a-1", "a-2", "elsewhere"}


async def test_naming_a_document_directly_does_not_get_around_off(library, monkeypatch):
    from src.figures import service as figures
    from src.knowledge import graph_rag
    from src.mcp import resources, tools_low
    store = library.store
    await store.put_figures("a-1", [{"figure_id": "f1", "assets": {}}])
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: store)
    schemas = lambda: resources.get_schema_resource(DUCKDB_DATABASE, ["ops"], library.registry, store)  # noqa: E731
    assert await figures.authorized_figure("a-1", "f1", ["ops"], store)
    assert "error" not in await resources.get_document_resource("a-1", ["ops"], store)
    assert "error" not in tools_low.lookup_document("a-1", ["ops"], library.vectors, store)
    assert len(schemas()["tables"]) == 3
    assert "a-1.pdf" in await graph_rag._get_allowed_filenames_for_query(["ops"], None)
    await library.save(active=False)
    for groups in (["ops"], ["ALL"]):
        with pytest.raises(FileNotFoundError):
            await figures.authorized_figure("a-1", "f1", groups, store)
        assert "error" in await resources.get_document_resource("a-1", groups, store)
        assert tools_low.lookup_document("a-1", groups, library.vectors, store)["error"]
        assert "a-1.pdf" not in await graph_rag._get_allowed_filenames_for_query(groups, None)
    assert len(schemas()["tables"]) == 1


async def test_the_database_tool_does_not_offer_tables_that_are_off(library, monkeypatch):
    from src.mcp import tools_low
    prompts = []
    monkeypatch.setattr(tools_low, "generate", lambda **kw: prompts.append(kw["user_prompt"]) or "SELECT 1")

    async def execute(url, sql):
        return []
    monkeypatch.setattr(tools_low, "execute_sql", execute)
    await tools_low.query_database("how many?", ["ops"], library.registry, metadata_store=library.store)
    assert "doc_a_1" in prompts[-1] and "doc_elsewhere" in prompts[-1]
    await library.save(active=False)
    await tools_low.query_database("how many?", ["ops"], library.registry, metadata_store=library.store)
    assert "doc_a_1" not in prompts[-1] and "doc_elsewhere" in prompts[-1]


async def test_saved_answers_are_not_reused_after_only_tables_changed(library, monkeypatch):
    from src.retrieval.query_scope import resolve_query_scope
    monkeypatch.setattr("src.api.routes_ingest.get_schema_registry", lambda: library.registry)
    before = await resolve_query_scope(["ops"], library.store)
    next(iter(library.registry._schemas.values())).acl_groups = ["legal"]
    assert (await resolve_query_scope(["ops"], library.store)).revision != before.revision
