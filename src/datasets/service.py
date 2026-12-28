"""Who can use the documents of a dataset, changed everywhere at once.

A document's groups are kept with the document, with each of its passages in the search
index, and with each table read from it. Every change to them goes through this module, so
the three always agree. Access is narrowed first and widened last: a change that stops
halfway can leave someone without access until it is repeated, never with access that was
taken away.
"""
from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select, update

from src.db.models import Dataset, DocumentRecord, RegisteredSchema, WebConnector
from src.ingestion.tabular_store import DUCKDB_DATABASE, duckdb_table_name

_lock = asyncio.Lock()
_BATCH = 200


class DatasetError(Exception):
    """Something the person can put right. They are shown the text."""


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
    """One sentence for each group that gains or loses something."""
    gains, losses = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    for change in plan.changes:
        kind = 0 if change.kind == "document" else 1
        for group in set(change.after) - set(change.before):
            gains[group][kind] += 1
        for group in set(change.before) - set(change.after):
            losses[group][kind] += 1
    return ([f"{g} gains access to {things(*gains[g])}." for g in sorted(gains)]
            + [f"{g} loses access to {things(*losses[g])}." for g in sorted(losses)])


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


async def plan_dataset(store, dataset, groups, include_own=False) -> Plan:
    docs = [d for d in await store.list_documents() if d.dataset_id == dataset.id]
    follows = {d.doc_id for d in docs if include_own or not d.own_groups}
    targets = {d.doc_id: list(groups if d.doc_id in follows else d.acl_groups or []) for d in docs}
    return Plan(targets, await _changes(store, docs, targets), [d for d in docs if d.doc_id not in follows],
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
    for doc_id, schemas in tables.items():
        for schema in schemas:
            live = registry.get_schema(schema.database, schema.table)
            if live is not None:
                live.acl_groups = list(targets[doc_id])
    await _index(vectors, targets)


async def save_dataset(store, vectors, registry, dataset_id: int, *, name: str, description: str,
                       groups: list[str], active: bool, include_own: bool = False) -> Plan:
    name = name.strip()
    if not name:
        raise DatasetError("Give the dataset a name.")
    async with _lock:
        dataset = await store.get_dataset(dataset_id)
        if dataset is None:
            raise LookupError("Dataset not found")
        if any(d.name == name and d.id != dataset_id for d in await store.list_datasets(active_only=False)):
            raise DatasetError(f'Another dataset is already called "{name}".')
        plan = await plan_dataset(store, dataset, groups, include_own)
        before = set(dataset.default_acl_groups or [])

        async def record(session):
            await session.execute(update(Dataset).where(Dataset.id == dataset_id).values(
                name=name, description=description.strip(), default_acl_groups=groups, active=active))
            if include_own:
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


async def set_document(store, vectors, registry, doc_id: str, *, groups: list[str] | None, own: bool | None = None, **fields):
    """Change one document. ``groups=None`` makes it use its dataset's groups again. ``own``
    says it keeps its groups from now on, even if they are the dataset's at the moment."""
    async with _lock:
        doc = await _document(store, doc_id)
        dataset = await _dataset_of(store, doc.dataset_id)
        theirs = list(dataset.default_acl_groups or []) if dataset else []
        if groups is None:
            if not theirs:
                raise DatasetError("Its dataset has no groups yet, so give the document its own.")
            groups, own = theirs, False
        elif own is not None:
            own = own and dataset is not None
        elif set(groups) == set(doc.acl_groups or []):
            own = doc.own_groups
        else:
            own = dataset is not None and set(groups) != set(theirs)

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
    groups = list(doc.acl_groups or []) if keep_groups or not theirs else theirs
    return dataset, groups, dataset is not None and (keep_groups or set(groups) != set(theirs))


async def plan_move(store, doc_id: str, dataset_id: int, keep_groups: bool):
    """What a move changes, and the dataset it goes to."""
    doc = await _document(store, doc_id)
    dataset, groups, _ = await _move_target(store, doc, dataset_id, keep_groups)
    return Plan({doc_id: groups}, await _changes(store, [doc], {doc_id: groups})), dataset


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


async def align_document(store, vectors, registry, doc_id: str) -> None:
    """Loading a document can take minutes. If its dataset's groups changed meanwhile, use the new ones."""
    async with _lock:
        doc = await store.get_document(doc_id)
        dataset = await _dataset_of(store, doc.dataset_id) if doc is not None and not doc.own_groups else None
        if dataset is not None and set(doc.acl_groups or []) != set(dataset.default_acl_groups or []):
            await _apply(store, vectors, registry, {doc_id: list(dataset.default_acl_groups or [])})
