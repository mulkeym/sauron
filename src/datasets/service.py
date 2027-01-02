"""Who can use the documents of a dataset, changed everywhere at once.

A document's groups are kept with the document, with each of its passages in the search
index, and with each table read from it. Every change to them goes through this module, so
the three always agree. Access is narrowed first and widened last: a change that stops
halfway can leave someone without access until it is repeated, never with access that was
taken away.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select, update

from src.datasets.everyone import OPEN, REFUSED, is_open, meant, without_open
from src.db.models import Dataset, DocumentRecord, RegisteredSchema, WebConnector
from src.ingestion.tabular_store import DUCKDB_DATABASE, duckdb_table_name

_lock = asyncio.Lock()
_BATCH = 200


def version(record) -> str:
    """Changes whenever a dataset's or document's name, groups or place does."""
    parts = [getattr(record, name, None) for name in ("name", "description", "active", "category", "dataset_id", "own_groups")]
    groups = record.default_acl_groups if hasattr(record, "default_acl_groups") else record.acl_groups
    parts += [sorted(groups or []), sorted(getattr(record, "managing_groups", None) or [])]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def _check(record, seen: str | None, **wanted) -> None:
    """Refuse a change made on an old view of the record. Repeating one that stopped halfway is fine."""
    def same(name, value):
        now = getattr(record, name)
        return set(now or []) == set(value or []) if isinstance(value, list) else now == value
    if seen is not None and seen != version(record) and not all(same(*item) for item in wanted.items()):
        raise Outdated("This was changed since you opened it. Reload the page, check what it says now, and try again.")


class DatasetError(Exception):
    """Something the person can put right. They are shown the text."""


class Outdated(DatasetError):
    """Someone else changed it in the meantime."""


@dataclass
class Change:
    kind: str  # "document" or "table"
    before: list[str]
    after: list[str]


@dataclass
class Plan:
    """What a change to a dataset does to its documents."""
    targets: dict[str, list[str]]
    changes: list[Change] = field(default_factory=list)
    own: list[DocumentRecord] = field(default_factory=list)  # keep the groups they have
    documents: int = 0
    tables: int = 0


def clean_groups(names, present=()) -> list[str]:
    """Group names as typed, without repeats. ``present`` are already in use, so they may stay."""
    groups = list(dict.fromkeys(name.strip() for name in names if name.strip()))
    if meant(groups):
        raise DatasetError(REFUSED)
    for name in groups:
        if name in present:
            continue
        if "," in name:
            raise DatasetError(f'"{name}" contains a comma. Add each group by itself; commas can\'t be part of a name.')
        if name == "ALL":
            raise DatasetError('"ALL" can\'t be used as a group. Add the groups that should have access.')
    return groups


def count(number: int, thing: str) -> str:
    return f"{number} {thing}" + ("" if number == 1 else "s")


def things(documents: int, tables: int) -> str:
    return " and ".join(count(n, thing) for n, thing in ((documents, "document"), (tables, "table")) if n)


def effects(plan: Plan) -> list[str]:
    """One sentence for each group that gains or loses something. Everybody comes first."""
    gains, losses = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    for change in plan.changes:
        kind = 0 if change.kind == "document" else 1
        for group in set(change.after) - set(change.before):
            gains[group][kind] += 1
        for group in set(change.before) - set(change.after):
            losses[group][kind] += 1
    first = lambda group: (group != OPEN, group)  # noqa: E731
    return ([f"{'Everyone' if g == OPEN else g} gains access to {things(*gains[g])}." for g in sorted(gains, key=first)]
            + [f"{'Everyone else' if g == OPEN else g} loses access to {things(*losses[g])}." for g in sorted(losses, key=first)])


async def tables_of(store, doc_ids) -> dict[str, list]:
    """The tables read from each document, which carry its ID in their names."""
    owners = {duckdb_table_name(doc_id, ""): doc_id for doc_id in doc_ids}
    found = defaultdict(list)
    for schema in await store.load_all_schemas():
        if schema.database == DUCKDB_DATABASE:
            cuts = (schema.table[:i + 1] for i, char in enumerate(schema.table) if char == "_")
            owner = next((owners[cut] for cut in cuts if cut in owners), None)
            if owner is not None:
                found[owner].append(schema)
    return found


async def _changes(store, docs, targets) -> list[Change]:
    tables, changes = await tables_of(store, targets), []
    for doc in docs:
        kept = [("document", doc.acl_groups or [])] + [("table", t.acl_groups or []) for t in tables[doc.doc_id]]
        changes += [Change(kind, before, targets[doc.doc_id]) for kind, before in kept
                    if set(before) != set(targets[doc.doc_id])]
    return changes


def inherited_groups(dataset, groups) -> list[str] | None:
    """What a new document gets from its dataset (nothing yet, if that has no groups). It
    follows the dataset from then on. ``None`` if it was given other groups, or has no dataset."""
    theirs = list(dataset.default_acl_groups or []) if dataset is not None else []
    return theirs if dataset is not None and (not groups or set(groups) == set(theirs)) else None


def groups_now(dataset, groups, inherited) -> list[str]:
    """The groups of a document that is still loading: its dataset's current ones if it follows
    that, whatever they were when it began. ``inherited`` is what ``inherited_groups`` said then.
    Only a document that follows an open dataset is open itself."""
    if dataset is not None and inherited is not None and (dataset.default_acl_groups or inherited):
        return list(dataset.default_acl_groups or [])
    return without_open(groups)


def _decides(dataset, groups) -> bool:
    """A dataset that never had groups doesn't decide yet, so its documents keep theirs."""
    return bool(groups or dataset.default_acl_groups)


async def plan_dataset(store, dataset, groups, include_own=False) -> Plan:
    docs = [d for d in await store.list_documents() if d.dataset_id == dataset.id]
    own = [d for d in docs if d.own_groups and not include_own]
    kept = {d.doc_id for d in (own if _decides(dataset, groups) else docs)}
    targets = {d.doc_id: list(d.acl_groups or [] if d.doc_id in kept else groups) for d in docs}
    return Plan(targets, await _changes(store, docs, targets), own,
                len(docs), sum(len(t) for t in (await tables_of(store, targets)).values()))


def _alike(targets: dict[str, list[str]]):
    """Batches of documents that get the same groups."""
    ids = defaultdict(list)
    for doc_id, groups in targets.items():
        ids[tuple(sorted(set(groups)))].append(doc_id)
    for groups, members in ids.items():
        for start in range(0, len(members), _BATCH):
            yield members[start:start + _BATCH], list(groups)


async def _index(vectors, targets) -> None:
    for ids, groups in _alike(targets):
        await asyncio.to_thread(vectors.synchronize_document_acl, ids, groups)


async def _write_tables(session, tables, targets) -> None:
    for doc_id, schemas in tables.items():
        names = [s.table for s in schemas]
        for start in range(0, len(names), _BATCH):
            await session.execute(update(RegisteredSchema).where(
                RegisteredSchema.database == DUCKDB_DATABASE, RegisteredSchema.table_name.in_(names[start:start + _BATCH]),
            ).values(acl_groups=targets[doc_id]))


def _share_live(registry, tables, targets) -> None:
    for doc_id, schemas in tables.items():
        for schema in schemas:
            live = registry.get_schema(schema.database, schema.table)
            if live is not None:
                live.acl_groups = list(targets[doc_id])


async def _apply(store, vectors, registry, targets: dict[str, list[str]], record=None) -> None:
    """Give each document its groups in every place. ``record(session)`` adds to the same transaction."""
    docs = [d for d in await store.list_documents() if d.doc_id in targets]
    tables = await tables_of(store, targets)
    await _index(vectors, {d.doc_id: set(d.acl_groups or []) & set(targets[d.doc_id])
                           for d in docs if set(d.acl_groups or []) != set(targets[d.doc_id])})
    async with store.session_factory() as session:
        for ids, groups in _alike(targets):
            await session.execute(update(DocumentRecord).where(DocumentRecord.doc_id.in_(ids)).values(acl_groups=groups))
        await _write_tables(session, tables, targets)
        if record is not None:
            await record(session)
        await session.commit()
    _share_live(registry, tables, targets)
    await _index(vectors, targets)


def reading_groups(dataset, groups: list[str], open_to_all: bool | None) -> list[str]:
    """What a dataset keeps as its reading groups. ``None`` leaves it open or closed."""
    return [*without_open(groups), *([OPEN] if (is_open(dataset) if open_to_all is None else open_to_all) else [])]


async def save_dataset(store, vectors, registry, dataset_id: int, *, name: str, description: str,
                       groups: list[str], active: bool, managing: list[str] | None = None, include_own: bool = False,
                       open_to_all: bool | None = None, seen: str | None = None) -> Plan:
    """``managing`` may change its files, if they can read it too. With ``open_to_all``, everybody can read it, also
    without signing in. ``None`` leaves either as it is.
    ``seen`` is the ``version`` a form showed. The save is refused if that is no longer the case."""
    name = name.strip()
    if not name:
        raise DatasetError("Give the dataset a name.")
    async with _lock:
        dataset = await store.get_dataset(dataset_id)
        if dataset is None:
            raise LookupError("Dataset not found")
        managing, groups = without_open(dataset.managing_groups if managing is None else managing), reading_groups(dataset, groups, open_to_all)
        _check(dataset, seen, name=name, description=description.strip(), default_acl_groups=groups,
               managing_groups=managing, active=active)
        if any(d.name == name and d.id != dataset_id for d in await store.list_datasets(active_only=False)):
            raise DatasetError(f'Another dataset is already called "{name}".')
        plan = await plan_dataset(store, dataset, groups, include_own)
        before = set(dataset.default_acl_groups or [])

        async def record(session):
            await session.execute(update(Dataset).where(Dataset.id == dataset_id).values(
                name=name, description=description.strip(), default_acl_groups=groups, managing_groups=managing,
                active=active))
            if include_own and _decides(dataset, groups):
                await session.execute(update(DocumentRecord).where(DocumentRecord.dataset_id == dataset_id)
                                      .values(own_groups=False))
            # A connector without groups of its own uses the dataset's, whatever they are by then.
            for connector in (await session.execute(select(WebConnector).where(
                    WebConnector.dataset_id == dataset_id))).scalars():
                if before and set(connector.acl_groups or []) == before:
                    connector.acl_groups = []
        await _apply(store, vectors, registry, plan.targets, record)
        return plan


async def create_dataset(store, name: str, description: str = ""):
    name = name.strip()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise DatasetError("Give the dataset a name with letters or numbers.")
    async with _lock:
        for dataset in await store.list_datasets(active_only=False):
            if dataset.name == name or dataset.slug == slug:
                raise DatasetError(f'Another dataset is already called "{dataset.name}".')
        return await store.add_dataset(name=name, slug=slug, description=description.strip())


async def _document(store, doc_id):
    doc = await store.get_document(doc_id)
    if doc is None:
        raise LookupError("Document not found")
    return doc


async def _dataset_of(store, dataset_id):
    return await store.get_dataset(dataset_id) if dataset_id else None


async def set_document(store, vectors, registry, doc_id: str, *, groups: list[str] | None, own: bool | None = None,
                       seen: str | None = None, **fields):
    """Change one document. ``groups=None`` makes it use its dataset's groups again. ``own``
    says it keeps its groups from now on, even if they are the dataset's at the moment.
    ``seen`` is the ``version`` a form showed."""
    async with _lock:
        doc = await _document(store, doc_id)
        dataset = await _dataset_of(store, doc.dataset_id)
        theirs = list(dataset.default_acl_groups or []) if dataset else []
        if groups is None:
            if not theirs:
                raise DatasetError("Its dataset has no groups yet, so give the document its own.")
            groups, own = theirs, False
        elif own is not None:
            groups, own = without_open(groups), own and dataset is not None
        elif set(without_open(groups)) == set(without_open(doc.acl_groups)):
            groups, own = list(doc.acl_groups or []), doc.own_groups
        else:
            groups = without_open(groups)
            own = dataset is not None and set(groups) != set(theirs)
        _check(doc, seen, acl_groups=groups, own_groups=own, **fields)

        async def record(session):
            await session.execute(update(DocumentRecord).where(DocumentRecord.doc_id == doc_id)
                                  .values(own_groups=own, **fields))
        await _apply(store, vectors, registry, {doc_id: groups}, record)
        return await _document(store, doc_id)


async def _move_target(store, doc, dataset_id: int, keep_groups: bool):
    dataset = await _dataset_of(store, dataset_id)
    if dataset_id and dataset is None:
        raise LookupError("Dataset not found")
    theirs = list(dataset.default_acl_groups or []) if dataset else []
    groups = without_open(doc.acl_groups) if keep_groups or not theirs else theirs
    return dataset, groups, dataset is not None and (keep_groups or set(groups) != set(theirs))


async def plan_move(store, doc_id: str, dataset_id: int, keep_groups: bool):
    """What a move changes, and the datasets it goes from and to."""
    doc = await _document(store, doc_id)
    dataset, groups, _ = await _move_target(store, doc, dataset_id, keep_groups)
    return Plan({doc_id: groups}, await _changes(store, [doc], {doc_id: groups})), await _dataset_of(store, doc.dataset_id), dataset


async def move_document(store, vectors, registry, doc_id: str, dataset_id: int, keep_groups: bool):
    """Put a document in another dataset, or in none (0). It gets the groups of the new one
    unless it keeps its own, or there are none to get."""
    async with _lock:
        doc = await _document(store, doc_id)
        _, groups, own = await _move_target(store, doc, dataset_id, keep_groups)

        async def record(session):
            await session.execute(update(DocumentRecord).where(DocumentRecord.doc_id == doc_id)
                                  .values(dataset_id=dataset_id, own_groups=own))
        await _apply(store, vectors, registry, {doc_id: groups}, record)
        return await _document(store, doc_id)


async def record_document(store, vectors, registry, *, doc_id: str, dataset_id: int, acl_groups: list[str],
                          inherited: list[str] | None, **fields):
    """The last step of loading a document: from here on, people can find it.

    Loading can take minutes, and its passages and tables were stored with the groups of
    when it began. If its dataset has other ones by now, they get those first.
    ``inherited`` is what ``inherited_groups`` said then.
    """
    async with _lock:
        dataset = await _dataset_of(store, dataset_id)
        groups = groups_now(dataset, acl_groups, inherited)
        if set(groups) != set(acl_groups or []):
            await _index(vectors, {doc_id: groups})
            tables = await tables_of(store, [doc_id])
            async with store.session_factory() as session:
                await _write_tables(session, tables, {doc_id: groups})
                await session.commit()
            _share_live(registry, tables, {doc_id: groups})
        doc = await store.add_document(doc_id=doc_id, dataset_id=dataset_id, acl_groups=groups,
                                       own_groups=dataset is not None and inherited is None, **fields)
        await store.add_activity(doc.uploaded_by, "added", doc_id, doc.filename, dataset_id)
        return doc


class DocumentDeleted(RuntimeError):
    """A document was deleted before it could get its new content."""


class PartlyReplaced(RuntimeError):
    """Reading a document again stopped after some of its content had been replaced."""


async def replace_document(store, vectors, registry, *, doc_id: str, staged_id: str, who: str = "admin",
                           file=None, **fields) -> None:
    """The last step of reading a document again: it gets the content stored under ``staged_id``.
    ``file`` is its new version, if there is one. That becomes its original.

    Until here, people find what it had before. It stays the same document, with the
    groups, category and dataset it has now, whatever they were when the reading began.
    """
    from src.figures.storage import FigureStore
    from src.ingestion.tabular_ingest import replace_tables
    from src.sources.storage import OriginalStore
    async with _lock:
        doc = await store.get_document(doc_id)
        if doc is None:
            raise DocumentDeleted("The document was deleted while it was being read again.")
        groups = list(doc.acl_groups or [])
        figures = [{k: v for k, v in f.items() if k != "doc_id"} for f in await store.list_figures([staged_id])]
        # Files first: nothing uses the new ones yet. Then the passages, which change all at once or not at all.
        try:
            if file is not None:
                await asyncio.to_thread(OriginalStore().retain, file, doc_id, fields["content_hash"])
            await asyncio.to_thread(FigureStore().adopt, doc_id, staged_id)
            await asyncio.to_thread(vectors.replace_document, doc_id, staged_id, groups, doc.category or "")
        except Exception:
            if file is not None:
                await asyncio.to_thread(OriginalStore().keep_only, doc_id, doc.content_hash)
            raise
        try:
            await replace_tables(doc_id, staged_id, groups, store, registry)
            await store.put_figures(doc_id, figures)
            await store.put_figures(staged_id, [])
            await store.update_document(doc_id, **fields)
            await asyncio.to_thread(FigureStore().keep_only, doc_id, {
                asset["key"] for figure in figures for asset in figure.get("assets", {}).values()})
            if file is not None:
                await asyncio.to_thread(OriginalStore().keep_only, doc_id, fields["content_hash"])
            await store.add_activity(who, "read again" if file is None else "replaced", doc_id,
                                     fields.get("filename", doc.filename), doc.dataset_id)
        except Exception as error:
            raise PartlyReplaced(str(error)) from error


async def connector_groups(store, connector) -> tuple[list[str], list[str] | None]:
    """Who can use what a connector finds, and its ``inherited_groups``."""
    async with _lock:
        connector = await store.get_web_connector(connector.id) or connector
        groups = list(connector.acl_groups or [])
        dataset = await _dataset_of(store, connector.dataset_id)
        inherited = inherited_groups(dataset, groups)
        return (groups if inherited is None else inherited), inherited


async def align_passages(store, vectors, doc_id: str) -> None:
    """For jobs that add passages to a document people already use. Its groups may have
    changed while they ran."""
    async with _lock:
        doc = await store.get_document(doc_id)
        if doc is not None:
            await _index(vectors, {doc_id: list(doc.acl_groups or [])})
