"""Wire clean spreadsheet sheets into the structured store + row narratives.

Called from the ingestion pipeline for spreadsheet documents. For each CLEAN
sheet: load rows into DuckDB, profile the columns (one LLM call), register +
persist the schema, and embed deterministic per-row narratives (the raw rows
stay authoritative in DuckDB). Fail-open per sheet — one bad sheet never aborts
the others or the surrounding document ingestion.
"""
import asyncio
import dataclasses
import logging
from pathlib import Path

from src.ingestion.tabular import (
    read_sheets, classify_sheet, SheetGrid, SheetClassification,
)
from src.ingestion.tabular_chunker import find_table_region, messy_region_narratives
from src.ingestion.tabular_store import (
    connect_tabular, load_sheet_to_duckdb, schema_from_sheet,
)
from src.ingestion.table_profiler import profile_table, build_row_narratives
from src.ingestion.embedder import embed_texts
from src.ingestion.side_by_side import side_by_side
from src.retrieval.models import ChunkMetadata
from src.agent.strategies.hint_resolver import resolve_hints

logger = logging.getLogger(__name__)


def _store_rows(con, sheets, doc_id) -> list:
    """Stores the rows of ``(grid, classification)`` pairs in DuckDB. Returns each sheet's
    column names, or the error that kept it from being stored.

    It takes the connection and closes it, because no question can read a table until then."""
    try:
        return [_store_sheet(con, grid, cls, doc_id) for grid, cls in sheets]
    finally:
        con.close()


def _store_sheet(con, grid, cls, doc_id):
    try:
        return load_sheet_to_duckdb(con, doc_id, grid.sheet_name, cls, grid)[1]
    except Exception as e:
        return e


def _register_clean_sheet(grid, cls, profile, doc_id, acl_groups, schema_registry):
    """Registers the schema of a stored sheet with what its profile says, and returns it."""
    schema = schema_from_sheet(doc_id, grid.sheet_name, cls, grid, acl_groups=acl_groups)
    for col in schema.columns:
        if col.name in profile.column_descriptions:
            col.description = profile.column_descriptions[col.name]
    if profile.table_description:
        schema.description = profile.table_description
    schema_registry.register(schema)
    return schema


def _resolve_column_glossaries(schema, category, dataset_id, hint_store):
    """ResolvedHints.column_glossaries for one schema, given its collection scope.
    Fail-safe -> {} on any error."""
    if hint_store is None:
        return {}
    try:
        doc_like = type("Doc", (), {"category": category or "",
                                    "dataset_id": dataset_id})()
        return resolve_hints(schema, doc_like, hint_store).column_glossaries
    except Exception:
        return {}


def _with_pages(narratives, row_pages):
    """Pair each non-empty narrative with its row's PDF page, if every row has one."""
    if len(row_pages) != len(narratives):
        row_pages = [None] * len(narratives)
    return [(n, page) for n, page in zip(narratives, row_pages) if n.strip()]


async def _save_and_embed_clean(metadata_store, vector_store, schema, col_names, profile,
                                data_rows, doc_id, filename, doc_type, acl_groups, category,
                                chunk_index, column_glossaries=None, row_pages=()):
    """Persist a clean sheet's schema and embed its per-row narratives. Returns
    the next chunk_index."""
    await metadata_store.save_schema(schema)
    rows = _with_pages(build_row_narratives(
        col_names, profile, data_rows, context=profile.table_description,
        column_glossaries=column_glossaries), row_pages)
    narratives = [n for n, _ in rows]
    if narratives:
        vectors = await asyncio.to_thread(embed_texts, narratives)
        metadatas = []
        for _, page in rows:
            metadatas.append(ChunkMetadata(
                doc_id=doc_id, filename=filename, doc_type=doc_type,
                chunk_index=chunk_index, start_char=0, acl_groups=acl_groups,
                category=category, chunk_size_tier="table_row", page=page, page_end=page,
            ))
            chunk_index += 1
        await asyncio.to_thread(vector_store.upsert, texts=narratives, vectors=vectors, metadatas=metadatas)
    return chunk_index


def _data_rows(grid, cls) -> list:
    return grid.rows[cls.header_row_index + 1:]


async def _connect_when_free():
    """DuckDB can't open its file for writing while a question about a table reads it."""
    import duckdb
    for wait in (0.1, 0.2, 0.5, 1, 2, 4):
        try:
            return connect_tabular(read_only=False)
        except duckdb.Error:
            await asyncio.sleep(wait)
    return connect_tabular(read_only=False)


async def ingest_spreadsheet_tables(file_path, doc_id, filename, doc_type, acl_groups,
                                    category, vector_store, metadata_store,
                                    schema_registry=None, generate_fn=None) -> int:
    """Backward-compatible wrapper: structured-ingest clean sheets only and
    return the count fully processed. New callers should use
    ``ingest_structured_sheets`` (which also returns grids/classifications and
    handles messy region narratives)."""
    _, _, ingested = await ingest_structured_sheets(
        file_path, doc_id, filename, doc_type, acl_groups, category,
        vector_store, metadata_store, schema_registry=schema_registry,
        generate_fn=generate_fn,
    )
    return len(ingested)


async def ingest_grids(grids, doc_id, filename, doc_type, acl_groups, category,
                       vector_store, metadata_store, schema_registry=None,
                       generate_fn=None, dataset_id=None, hint_store=None, strict=False):
    """Structured-ingest a list of already-acquired SheetGrids: clean sheets ->
    DuckDB + schema + per-row narratives; messy sheets -> region narratives.
    Returns (classifications, ingested_names). Fully fail-open per grid, unless
    ``strict``. Shared by Excel (ingest_structured_sheets) and PDF (pipeline PDF branch)."""
    if schema_registry is None:
        from src.api.routes_ingest import get_schema_registry
        schema_registry = get_schema_registry()
    if hint_store is None:
        from src.api.routes_ingest import get_hint_store
        hint_store = get_hint_store()

    classifications = [classify_sheet(g) for g in grids]
    for g, c in zip(grids, classifications):
        logger.info(
            f"Tabular ingest [{filename}]: sheet '{g.sheet_name}' classified {c.route.upper()} "
            f"({len(g.rows)} rows, header_row={c.header_row_index})")
    ingested: set[str] = set()
    chunk_index = 0
    clean = [(g, c) for g, c in zip(grids, classifications) if c.route == "clean"]
    columns, profiles = {}, {}
    if clean:
        stored = await asyncio.to_thread(_store_rows, await _connect_when_free(), clean, doc_id)
        columns = {id(grid): names for (grid, _), names in zip(clean, stored)}
        # Each table takes one call to the model, so several are made at once.
        described = [(g, c) for g, c in clean if not isinstance(columns[id(g)], Exception)]
        profiles = dict(zip([id(g) for g, _ in described], await asyncio.to_thread(
            side_by_side, lambda sheet: profile_table(
                sheet[0].sheet_name, columns[id(sheet[0])], sheet[1].column_dtypes,
                _data_rows(*sheet)[:5], generate_fn=generate_fn), described)))
    for grid, cls in zip(grids, classifications):
        if cls.route == "clean":
            try:
                col_names, data_rows = columns[id(grid)], _data_rows(grid, cls)
                if isinstance(col_names, Exception):
                    raise col_names
                profile = profiles[id(grid)]
                schema = _register_clean_sheet(grid, cls, profile, doc_id, acl_groups, schema_registry)
                column_glossaries = _resolve_column_glossaries(
                    schema, category, dataset_id, hint_store)
                chunk_index = await _save_and_embed_clean(
                    metadata_store, vector_store, schema, col_names, profile,
                    data_rows, doc_id, filename, doc_type, acl_groups, category,
                    chunk_index, column_glossaries=column_glossaries,
                    row_pages=grid.row_pages[cls.header_row_index + 1:])
                ingested.add(grid.sheet_name)
                logger.info(
                    f"Tabular ingest [{filename}]: sheet '{grid.sheet_name}' CLEAN -> "
                    f"structured ({len(data_rows)} data rows to DuckDB + schema + "
                    f"narratives); full-text chunks suppressed")
            except Exception as e:
                logger.warning(
                    f"Tabular ingest: failed on clean sheet '{grid.sheet_name}' "
                    f"of {filename}: {e}")
                if strict:
                    raise
                continue
        else:  # messy: deterministic region narratives (no LLM, no DuckDB)
            try:
                region = find_table_region(grid.rows)
                if region is None:
                    logger.info(
                        f"Tabular ingest [{filename}]: sheet '{grid.sheet_name}' MESSY -> "
                        f"no table-like region; full-text chunks only")
                    continue
                narratives = messy_region_narratives(grid, region)
                if not narratives:
                    logger.info(
                        f"Tabular ingest [{filename}]: sheet '{grid.sheet_name}' MESSY -> "
                        f"region {region} produced no narratives; full-text chunks only")
                    continue
                logger.info(
                    f"Tabular ingest [{filename}]: sheet '{grid.sheet_name}' MESSY -> "
                    f"region rows {region}, {len(narratives)} region narrative(s) + "
                    f"full-text chunks")
                rows = _with_pages(narratives, grid.row_pages[region[0] + 1:region[1]])
                vectors = await asyncio.to_thread(embed_texts, narratives)
                metadatas = [ChunkMetadata(
                    doc_id=doc_id, filename=filename, doc_type=doc_type,
                    chunk_index=chunk_index + i, start_char=0, acl_groups=acl_groups,
                    category=category, chunk_size_tier="table_row", page=page, page_end=page,
                ) for i, (_, page) in enumerate(rows)]
                chunk_index += len(narratives)
                await asyncio.to_thread(vector_store.upsert, texts=narratives, vectors=vectors, metadatas=metadatas)
            except Exception as e:
                logger.warning(
                    f"Tabular ingest: region narratives failed on messy sheet "
                    f"'{grid.sheet_name}' of {filename}: {e}")
                if strict:
                    raise
                continue
    return classifications, ingested


async def ingest_structured_sheets(file_path, doc_id, filename, doc_type, acl_groups,
                                   category, vector_store, metadata_store,
                                   schema_registry=None, generate_fn=None,
                                   dataset_id=None, hint_store=None):
    """Read a spreadsheet's sheets once, then structured-ingest them via
    ingest_grids. Returns (grids, classifications, ingested_names). dataset_id is
    forwarded so dataset-scoped glossaries (more stable than auto-category)
    annotate the row narratives."""
    try:
        grids = read_sheets(Path(file_path))
    except Exception as e:
        logger.warning(f"Tabular ingest: could not read sheets from {filename}: {e}")
        return [], [], set()
    classifications, ingested = await ingest_grids(
        grids, doc_id, filename, doc_type, acl_groups, category,
        vector_store, metadata_store, schema_registry=schema_registry,
        generate_fn=generate_fn, dataset_id=dataset_id, hint_store=hint_store)
    logger.info(f"Tabular ingest: structured {len(ingested)} clean sheet(s) from {filename}")
    return grids, classifications, ingested


async def populate_schema_registry(metadata_store, schema_registry) -> int:
    """Load every persisted TableSchema into the in-memory registry. Returns count."""
    schemas = await metadata_store.load_all_schemas()
    for schema in schemas:
        schema_registry.register(schema)
    return len(schemas)


async def populate_hint_store(metadata_store, hint_store) -> int:
    """Load all persisted SchemaHints into the in-memory HintStore. Returns count."""
    hints = await metadata_store.load_all_hints()
    for h in hints:
        hint_store.register(h)
    return len(hints)


SPREADSHEET_DOC_TYPES = ("xlsx", "xls", "csv", "tsv")


async def cleanup_spreadsheet_tables(doc_id, metadata_store, schema_registry=None) -> int:
    """Drop a document's DuckDB tables and delete/unregister its schemas.

    Symmetric with the spreadsheet branch in the ingestion entry points — called
    from EVERY document-delete path, because the standard delete (metadata +
    chunks + KG) does NOT otherwise
    clean the structured store, leaving orphaned DuckDB tables and stale schemas
    (which would reload into the registry on restart). Fail-open. Returns the
    number of DuckDB tables dropped. A no-op for non-spreadsheet docs (no tables
    match the prefix).
    """
    if schema_registry is None:
        from src.api.routes_ingest import get_schema_registry
        schema_registry = get_schema_registry()

    from src.ingestion.tabular_store import connect_tabular, duckdb_table_name
    prefix = duckdb_table_name(doc_id, "")  # "doc_<safe_doc_id>_"

    # Remove this doc's schemas from the persistent store AND the live registry.
    try:
        for sc in await metadata_store.load_all_schemas():
            if sc.table.startswith(prefix):
                await metadata_store.delete_schema(sc.database, sc.table)
                schema_registry.remove(sc.database, sc.table)
    except Exception as e:
        logger.warning(f"Schema cleanup failed for doc {doc_id}: {e}")

    # Drop this doc's DuckDB tables.
    dropped = 0
    try:
        con = connect_tabular(read_only=False)
        try:
            tables = [r[0] for r in con.execute(
                "SELECT table_name FROM information_schema.tables").fetchall()]
            for t in tables:
                if t.startswith(prefix):
                    con.execute(f'DROP TABLE IF EXISTS "{t}"')
                    dropped += 1
        finally:
            con.close()
    except Exception as e:
        logger.warning(f"DuckDB table cleanup failed for doc {doc_id}: {e}")

    return dropped


async def replace_tables(doc_id, staged_id, groups, metadata_store, schema_registry) -> None:
    """Swap a document's tables for those stored under ``staged_id``, which get its name and groups."""
    from src.ingestion.tabular_store import DUCKDB_DATABASE, duckdb_table_name
    ours, staged = duckdb_table_name(doc_id, ""), duckdb_table_name(staged_id, "")
    schemas = [s for s in await metadata_store.load_all_schemas()
               if s.database == DUCKDB_DATABASE and s.table.startswith((ours, staged))]
    if not schemas:
        return
    con = await _connect_when_free()
    try:
        names = [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()]
        con.execute("BEGIN")
        try:
            for name in names:
                if name.startswith(ours):
                    con.execute(f'DROP TABLE "{name}"')
            for name in names:
                if name.startswith(staged):
                    con.execute(f'ALTER TABLE "{name}" RENAME TO "{ours + name.removeprefix(staged)}"')
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()
    new = [dataclasses.replace(s, table=ours + s.table.removeprefix(staged), acl_groups=list(groups),
                               description=s.description.replace(staged_id, doc_id))
           for s in schemas if s.table.startswith(staged)]
    for schema in new:
        await metadata_store.save_schema(schema)
        schema_registry.register(schema)
    for name in {s.table for s in schemas} - {s.table for s in new}:
        await metadata_store.delete_schema(DUCKDB_DATABASE, name)
        schema_registry.remove(DUCKDB_DATABASE, name)


async def purge_orphan_schemas(metadata_store, schema_registry=None) -> int:
    """Drop DuckDB tables and delete/unregister schemas whose doc_id has no live
    document in the metadata store (e.g. leftover test fixtures). Only operates on
    the ``doc_`` table namespace. Fail-open. Returns the number of orphan schemas
    removed."""
    if schema_registry is None:
        from src.api.routes_ingest import get_schema_registry
        schema_registry = get_schema_registry()

    from src.ingestion.tabular_store import connect_tabular, duckdb_table_name

    try:
        live_docs = await metadata_store.list_documents()
        live_prefixes = [duckdb_table_name(d.doc_id, "") for d in live_docs]
    except Exception as e:
        logger.warning(f"Orphan schema purge aborted (could not list live docs): {e}")
        return 0

    def _is_orphan(table_name: str) -> bool:
        # Only our namespace; orphan if no live doc prefix matches.
        return table_name.startswith("doc_") and not any(
            table_name.startswith(p) for p in live_prefixes)

    removed = 0
    try:
        for sc in await metadata_store.load_all_schemas():
            if _is_orphan(sc.table):
                await metadata_store.delete_schema(sc.database, sc.table)
                schema_registry.remove(sc.database, sc.table)
                removed += 1
    except Exception as e:
        logger.warning(f"Orphan schema purge failed: {e}")

    try:
        con = connect_tabular(read_only=False)
        try:
            tables = [r[0] for r in con.execute(
                "SELECT table_name FROM information_schema.tables").fetchall()]
            for t in tables:
                if _is_orphan(t):
                    con.execute(f'DROP TABLE IF EXISTS "{t}"')
        finally:
            con.close()
    except Exception as e:
        logger.warning(f"Orphan DuckDB table purge failed: {e}")

    logger.info(f"Orphan schema purge removed {removed} schema(s)")
    return removed
