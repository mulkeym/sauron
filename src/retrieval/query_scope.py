"""Resolve document permissions before retrieval or answer-cache reuse."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from src.config import settings


@dataclass(frozen=True)
class QueryScope:
    doc_ids: tuple[str, ...]
    revision: str
    edition_decisions: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    missing_details: tuple[str, ...] = ()
    edition_candidates: tuple = ()
    left_out: tuple[str, ...] = ()  # visible documents in an edition that answers don't use


def resolve_query_scope_sync(user_groups, metadata_store=None, **kwargs):
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(resolve_query_scope(user_groups, metadata_store, **kwargs))
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return pool.submit(asyncio.run, resolve_query_scope(user_groups, metadata_store, **kwargs)).result()


def scoped_schemas(registry, state):
    from src.ingestion.tabular_store import DUCKDB_DATABASE, duckdb_table_name
    schemas = registry.list_for_user(state.get("user_groups", []))
    allowed = state.get("allowed_doc_ids")
    if allowed is None:
        return schemas
    prefixes = tuple(duckdb_table_name(d, "") for d in allowed)
    return [s for s in schemas
            if (s.database == DUCKDB_DATABASE and s.table.startswith(prefixes))
            # The tables of an outside database belong to no dataset.
            or (s.database != DUCKDB_DATABASE and state.get("dataset_ids") is None)]


def in_datasets(doc, dataset_ids) -> bool:
    """Whether a question that is limited to these datasets may use the document. ``None`` is no limit; an empty list allows nothing."""
    return dataset_ids is None or doc.dataset_id in dataset_ids


async def resolve_query_scope(user_groups, metadata_store=None, *, dataset_ids=None,
                              allowed_doc_ids=None, mode="full", answer_profile=None, question="", conversation=None) -> QueryScope:
    if metadata_store is None:
        from src.api.routes_ingest import get_metadata_store
        metadata_store = get_metadata_store()
    # Read the authoritative catalog, not stale ACL values in vector/graph indexes.
    docs = await metadata_store.list_documents()
    off = await metadata_store.off_dataset_ids() if hasattr(metadata_store, "off_dataset_ids") else set()
    allowed = set(allowed_doc_ids) if allowed_doc_ids is not None else None
    visible = [d for d in docs
               if d.dataset_id not in off
               and ("ALL" in user_groups or set(user_groups).intersection(d.acl_groups))
               and in_datasets(d, dataset_ids)
               and (allowed is None or d.doc_id in allowed)]
    selection = None
    if settings.revision_selection_enabled and question:
        from src.retrieval.editions import select_editions
        selection = select_editions(visible, question, conversation)
    doc_ids = tuple(selection.doc_ids if selection else sorted(d.doc_id for d in visible))
    # Invalidate conservatively on any catalog change, including deletions,
    # source edits, ACL changes, and newly added documents. Never cache a result
    # across a changed retrieval/model configuration or evidence format.
    fields = ("doc_id", "content_hash", "filename", "doc_type", "acl_groups",
              "dataset_id", "category", "source_url", "chunk_count", "summary",
              "metadata_tags", "created_at")
    records = [{k: getattr(d, k, None) for k in fields} for d in docs]
    # LanceDB versions change on index content/ACL mutations even when catalog
    # metadata happens to be unchanged. Opening an existing table does not load models.
    index_revision = None
    from pathlib import Path
    if Path(settings.lancedb_path).exists():
        import lancedb
        db = lancedb.connect(settings.lancedb_path)
        if settings.lancedb_table_name in db.table_names():
            index_revision = db.open_table(settings.lancedb_table_name).version
    from src.agent.synthesizer import get_system_prompt, USER_PROMPT_TEMPLATE, FORMAT_REPAIR, QUOTE_REPAIR, UNREAD_RULE, SEARCH_RULE
    from src.agent.classifier import get_classification_prompt
    from src.agent.profiles import AnswerProfile
    from src.agent.strategies.technical import GUIDANCE
    if answer_profile is None:
        from src.agent.profiles import active_snapshot
        answer_profile = active_snapshot()
    figures = await metadata_store.list_figures(list(doc_ids)) if hasattr(metadata_store, "list_figures") else []
    figure_revision = sorted((f["doc_id"], f["figure_id"], repr(f.get("assets", {}))) for f in figures)
    from src.api.routes_ingest import get_schema_registry
    tables = sorted((s.database, s.table, sorted(s.acl_groups or [])) for s in get_schema_registry().list_all())
    payload = {"figure_revision": figure_revision, "tables": tables,
        "format": 18, "conversation": conversation or [], "edition_decisions": selection.decisions if selection else {}, "documents": sorted(records, key=lambda d: d["doc_id"]),
        "groups": sorted(set(user_groups)), "allowed": doc_ids,
        "datasets": None if dataset_ids is None else sorted(set(dataset_ids)), "mode": mode,
        "index_revision": index_revision,
        "settings": settings.model_dump(),
        "prompts": [get_system_prompt(answer_profile), USER_PROMPT_TEMPLATE, GUIDANCE, FORMAT_REPAIR, QUOTE_REPAIR, UNREAD_RULE, SEARCH_RULE,
                    get_classification_prompt(AnswerProfile.model_validate(answer_profile["config"]) if answer_profile else None)],
        "answer_profile": answer_profile,
    }
    revision = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    decisions = selection.decisions if selection else {}
    for doc in visible:
        if doc.doc_id in doc_ids:
            decisions.setdefault(doc.doc_id, {})['source_revision'] = getattr(doc, 'content_hash', '') or ''
    return QueryScope(doc_ids, revision, decisions,
                      tuple(selection.warnings) if selection else (),
                      tuple(selection.missing_details) if selection else (),
                      tuple(selection.candidates) if selection else (),
                      tuple(sorted({d.doc_id for d in visible} - set(doc_ids))))
