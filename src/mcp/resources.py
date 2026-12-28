import asyncio
from src.db.metadata import MetadataStore
from src.db.schema_registry import SchemaRegistry


async def get_document_resource(doc_id: str, user_groups: list[str], metadata_store: MetadataStore) -> dict:
    doc = await metadata_store.get_document(doc_id)
    if doc is None:
        return {"error": "Document not found"}
    if "ALL" not in user_groups and not any(g in doc.acl_groups for g in user_groups):
        return {"error": "Access denied for this document"}
    if doc.dataset_id in await metadata_store.off_dataset_ids():
        return {"error": "Document not found"}
    return {
        "doc_id": doc.doc_id,
        "filename": doc.filename,
        "doc_type": doc.doc_type,
        "category": doc.category,
        "acl_groups": doc.acl_groups,
        "chunk_count": doc.chunk_count,
    }


def _usable_documents(user_groups: list[str], metadata_store: MetadataStore) -> list:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(metadata_store.list_documents(user_groups=user_groups))
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return pool.submit(asyncio.run, metadata_store.list_documents(user_groups=user_groups)).result()


def get_category_resource(category_name: str, user_groups: list[str], metadata_store: MetadataStore) -> dict:
    docs = _usable_documents(user_groups, metadata_store)
    category_docs = [d for d in docs if d.category == category_name]
    return {
        "name": category_name,
        "doc_count": len(category_docs),
        "documents": [
            {"doc_id": d.doc_id, "filename": d.filename, "doc_type": d.doc_type}
            for d in category_docs
        ],
    }


def get_schema_resource(database_name: str, user_groups: list[str], schema_registry: SchemaRegistry,
                        metadata_store: MetadataStore | None = None) -> dict:
    from src.retrieval.query_scope import scoped_schemas
    state = {"user_groups": user_groups}
    if metadata_store is not None:
        state["allowed_doc_ids"] = [d.doc_id for d in _usable_documents(user_groups, metadata_store)]
    schemas = scoped_schemas(schema_registry, state)
    db_schemas = [s for s in schemas if s.database == database_name]
    return {
        "database": database_name,
        "tables": [
            {
                "table": s.table,
                "description": s.description,
                "columns": [
                    {"name": c.name, "dtype": c.dtype, "description": c.description}
                    for c in s.columns
                ],
            }
            for s in db_schemas
        ],
    }
