"""File-metadata (catalog) Q&A: text-to-SQL over an ACL-pre-filtered in-memory
DuckDB catalog of the documents the asking user can access."""
import logging
import re
from collections import Counter
from datetime import date, datetime
from urllib.parse import unquote

from src.agent.strategies.structured import generate_sql, StructuredLookupTrace
from src.ingestion.tabular_store import execute_duckdb_sql
from src.retrieval.models import RetrievedChunk, ChunkMetadata

logger = logging.getLogger(__name__)

CATALOG_SCHEMA = """Table "files" — one row per document the user can access:
  doc_id VARCHAR, filename VARCHAR, doc_type VARCHAR (e.g. 'pdf','xlsx','docx'),
  dataset VARCHAR (dataset name), category VARCHAR, uploaded_by VARCHAR,
  created_at TIMESTAMPTZ (when the file was uploaded), chunk_count INTEGER,
  summary VARCHAR, source_url VARCHAR (origin URL for web-connector files; '' if uploaded directly),
  tags VARCHAR (lowercased extracted entities/organizations/amounts/topics/identifiers).
Table "datasets" — name VARCHAR, description VARCHAR.
Table "categories" — name VARCHAR, description VARCHAR.
Rules: use ILIKE for case-insensitive text/tag matching; use COUNT for "how many";
filenames are stored human-readable (spaces, not %20) — match them with ILIKE and
wildcards (e.g. filename ILIKE '%newsletter january 2021%'), not exact =, since the
user may give a partial or differently-spaced name;
when listing specific files, always SELECT filename AND doc_id;
only add LIMIT when the question asks for a number of rows."""

# How much of the file list a model gets when no query could answer the question.
SNAPSHOT_CHARS = 40_000

_FILES = r"(?:files|documents|docs)"
_NO_LIMIT = r"(?:(?:all|the|your|our|my|these|those|any|available|current)\s+)*"  # words that leave no file out
_USE = r"(?:see|use|access|search|read|query|ask(?:\s+you)?\s+about)"
_ANY_FILE = rf"""(?:\s+(?:
    (?:that\s+)?(?:are|is)(?:\s+(?:there|available|here|loaded|indexed))+ | available | here | there
    | do\s+(?:you|we|i)\s+(?:currently\s+)?have(?:\s+access\s+to|\s+available|\s+here)?
    | (?:that\s+)?(?:you|we|i)\s+(?:have(?:\s+access\s+to)?|can\s+{_USE})
    | can\s+(?:you|we|i)\s+{_USE} | (?:to|for)\s+(?:me|us)))*"""
_ALL_FILES = re.compile(rf"""(?:(?:what(?:\s+are)?|which|how\s+many)\s+|(?:list|show|display|give)\s+(?:(?:me|us)\s+)?)
    {_NO_LIMIT}{_FILES}{_ANY_FILE}""", re.X)
# Files of one kind, dataset, uploader or time, which the catalog can pick out.
_SOME_FILES = re.compile(rf"""(?:what|which|(?:list|show|display|give)(?:\s+(?:me|us))?)\s+
    (?:(?!(?:to|for|in|on|of|that|which|is|are|do|does|from|with|by|about|at)\b)[\w.'-]+\s+){{0,5}}{_FILES}
    (?:{_ANY_FILE}|\s+on\b.*|\s+(?:(?:that\s+|which\s+)?(?:are|were)\s+)?
        (?:in|from|of|about|by|related|tagged|named|called|uploaded|added|(?:pdf|visio|word|excel|powerpoint)s?)\b.*)""", re.X)
# Whether a file has pictures is known. What is in them takes a search.
_PICTURED_FILES = re.compile(rf"""(?:what|which|(?:list|show|display|give)(?:\s+(?:me|us))?)\s+{_NO_LIMIT}{_FILES}{_ANY_FILE}
    \s+(?:(?:that|which)\s+)?(?:contain|containing|include|including|have|with)\s+(?:any\s+|some\s+)?
    (?:diagrams?|pictures?|images?|figures?|illustrations?)(?:\s+in\s+(?:them|it))?""", re.X)
# Answered from the catalog alone, without a model.
FROM_CATALOG = {"all", "pictured"}
# These ask for more than a list, or for a choice that a list wouldn't show.
_MORE_THAN_A_LIST = re.compile(r"""\b(?:and|or|but|then|how(?!\s+many)|why|when|who|whose|where|explain|summar\w*|describ\w*|contents?
    |contain\w*|mention\w*|each|their|its|compar\w*|differ\w*|most|least|best|newest|latest|oldest|recent\w*
    |larg\w*|small\w*|long\w*|short\w*|first|last(?!\s+(?:week|month|year))|top|size|pages?|steps?|sort\w*|order\w*|group\w*)\b""", re.X)


def file_list_question(question) -> str:
    """What list of files a question asks for, if that is all it asks for: "all", "pictured" (the files
    with pictures), "some" (another part of them) or "" (not a list)."""
    from src.figures.service import visual_question
    q = " ".join((question or "").lower().split()).strip(" ?!.")
    q = re.sub(r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?", "", q)
    q = re.sub(r"[,\s]+please$", "", q)
    q = re.sub(r"^(?:tell|show)\s+me\s+(?=what|which|how\s+many)", "", q)
    q = re.sub(r"(^|\s)(?:an?\s+|the\s+)?(?:full\s+|complete\s+)?list\s+of\s+(?:all\s+of\s+)?",
               lambda m: m[1] or ("list " if not m.start() else ""), q)
    if visual_question(q):
        return "pictured" if _PICTURED_FILES.fullmatch(q) else ""
    if _MORE_THAN_A_LIST.search(q):
        return ""
    return "all" if _ALL_FILES.fullmatch(q) else "some" if _SOME_FILES.fullmatch(q) else ""


def _clean_filename(name) -> str:
    """Decode URL-encoded filenames (web-connector docs are stored with %20 etc.)
    so the catalog exposes human-readable names that match natural-language queries."""
    return unquote(name or "")


def _flatten_tags(metadata_tags) -> str:
    """Flatten the extracted metadata_tags dict into one lowercased searchable string."""
    if not metadata_tags:
        return ""
    vals = []
    for field in ("entities", "organizations", "amounts", "topics", "identifiers"):
        for v in (metadata_tags.get(field) or []):
            vals.append(str(v))
    return " ".join(vals).lower()


def build_catalog_connection(docs, dataset_names=None, datasets=None, categories=None):
    """Build an ephemeral in-memory DuckDB with a `files` table (one row per doc)
    and optional `datasets`/`categories` tables. enable_external_access=False so
    LLM-generated SELECTs cannot reach the filesystem or network."""
    import duckdb
    dataset_names = dataset_names or {}
    con = duckdb.connect(":memory:", config={"enable_external_access": False})
    con.execute("SET TimeZone='UTC'")
    con.execute("""CREATE TABLE files (
        doc_id VARCHAR, filename VARCHAR, doc_type VARCHAR, dataset VARCHAR,
        category VARCHAR, uploaded_by VARCHAR, created_at TIMESTAMPTZ,
        chunk_count INTEGER, summary VARCHAR, source_url VARCHAR, tags VARCHAR)""")
    for d in docs:
        con.execute(
            "INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [d.doc_id, _clean_filename(d.filename), d.doc_type,
             dataset_names.get(getattr(d, "dataset_id", 0), ""),
             getattr(d, "category", "") or "",
             getattr(d, "uploaded_by", "") or "",
             getattr(d, "created_at", None),
             getattr(d, "chunk_count", 0) or 0,
             getattr(d, "summary", "") or "",
             getattr(d, "source_url", "") or "",
             _flatten_tags(getattr(d, "metadata_tags", None))])
    if datasets is not None:
        con.execute("CREATE TABLE datasets (name VARCHAR, description VARCHAR)")
        for ds in datasets:
            con.execute("INSERT INTO datasets VALUES (?,?)",
                        [ds.name, getattr(ds, "description", "") or ""])
    if categories is not None:
        con.execute("CREATE TABLE categories (name VARCHAR, description VARCHAR)")
        for c in categories:
            con.execute("INSERT INTO categories VALUES (?,?)",
                        [c.name, getattr(c, "description", "") or ""])
    return con


_ALLOWED = {"files", "datasets", "categories"}


def _json_safe_rows(rows):
    """Convert datetime/date cell values to ISO strings so result rows are JSON-serializable
    (the catalog `created_at` column is a TIMESTAMPTZ)."""
    return [
        {k: (v.isoformat() if isinstance(v, (datetime, date)) else v) for k, v in r.items()}
        for r in rows
    ]


def _citations_from_rows(rows, docs) -> list:
    """Build file citations for result rows that name a real document (doc_id)."""
    by_id = {d.doc_id: d for d in docs}
    chunks, seen = [], set()
    for r in rows:
        did = r.get("doc_id")
        if did and did in by_id and did not in seen:
            seen.add(did)
            d = by_id[did]
            chunks.append(RetrievedChunk(
                text=f"{d.filename} (type: {d.doc_type}): {getattr(d, 'summary', '') or ''}",
                score=0.9,  # catalog hits rank high vs. vector chunks
                metadata=ChunkMetadata(
                    doc_id=d.doc_id, filename=d.filename, doc_type=d.doc_type,
                    chunk_index=0, start_char=0,
                    acl_groups=getattr(d, "acl_groups", []) or []),
            ))
    return chunks


def _catalog_snapshot_chunk(docs, dataset_names=None) -> RetrievedChunk:
    """ACL-filtered prose snapshot of the catalog: totals + rollups + a file list."""
    by_type = Counter(d.doc_type for d in docs)
    lines = [f"Total documents you can access: {len(docs)}",
             "By type: " + ", ".join(f"{k}: {v}" for k, v in sorted(by_type.items()))]
    size, listed = 0, 0
    for d in docs:
        dataset = (dataset_names or {}).get(getattr(d, "dataset_id", 0))
        line = (f"- {_clean_filename(d.filename)} (type {d.doc_type}, " + (f"dataset {dataset}, " if dataset else "")
                + (f"uploaded {d.created_at.date()}, " if getattr(d, "created_at", None) else "")
                + f"{getattr(d, 'chunk_count', 0) or 0} chunks)")
        size += len(line) + 1
        if size > SNAPSHOT_CHARS:
            break
        lines.append(line)
        listed += 1
    if more := len(docs) - listed:
        lines.append(f"{more} more {'document is' if more == 1 else 'documents are'} not listed here.")
    return RetrievedChunk(
        text="Document catalog (metadata):\n" + "\n".join(lines),
        score=0.3,
        metadata=ChunkMetadata(
            doc_id="metadata-context", filename="metadata_context",
            doc_type="metadata", chunk_index=0, start_char=0, acl_groups=["ALL"]),  # safe: the doc list is already ACL-filtered upstream by list_documents(user_groups)
    )


def _file_listing(docs, all_docs, dataset_names, unused, *, filtered=False, by_topic=False, pictures=None, failed=False) -> dict:
    """What an answer needs to list files, without anything a model wrote.

    If none fits, or the question could not be turned into a query, all files are
    listed, so that people can check for themselves.
    """
    matching = 0 if failed else len(docs)
    if not matching and pictures is None:
        docs = all_docs
    rows = [{"doc_id": d.doc_id, "filename": _clean_filename(d.filename), "doc_type": d.doc_type or "",
             "dataset": dataset_names.get(getattr(d, "dataset_id", 0), ""),
             "added": d.created_at.date().isoformat() if getattr(d, "created_at", None) else "",
             "summary": getattr(d, "summary", "") or "", "source_url": getattr(d, "source_url", "") or "",
             "source_revision": getattr(d, "content_hash", "") or "", "unused": d.doc_id in unused,
             "pictures": (pictures or {}).get(d.doc_id, 0)}
            for d in docs]
    rows.sort(key=lambda r: (r["dataset"].lower(), r["filename"].lower(), r["doc_id"]))
    return {"rows": rows, "matching": matching, "failed": failed, "total": len(all_docs),
            "filtered": filtered, "by_topic": by_topic, "pictured": pictures is not None}


async def retrieve_metadata_catalog(state, metadata_store=None, generate_fn=None) -> dict:
    """Answer a catalog question via text-to-SQL over the ACL-filtered in-memory
    catalog. Falls back to a prose snapshot on SQL error or empty result."""
    question = state["question"]
    user_groups = state.get("user_groups", [])
    if metadata_store is None:
        from src.api.routes_ingest import get_metadata_store
        metadata_store = get_metadata_store()

    docs = await metadata_store.list_documents(user_groups)
    if state.get("allowed_doc_ids") is not None:
        # Answers leave out other editions of a document, but they are files too.
        listed = {*state["allowed_doc_ids"], *state.get("left_out_doc_ids", [])}
        docs = [d for d in docs if d.doc_id in listed]
    try:
        datasets = await metadata_store.list_datasets(active_only=True)
    except Exception:
        datasets = []
    try:
        categories = await metadata_store.list_categories()
    except Exception:
        categories = []
    datasets = [ds for ds in datasets if ds.id in {d.dataset_id for d in docs}]
    categories = [c for c in categories if c.name in {d.category for d in docs}]
    dataset_names = {getattr(ds, "id", 0): ds.name for ds in datasets}

    trace = StructuredLookupTrace(query_type="metadata")
    attempts = state.get("retrieval_attempts", 0) + 1
    asked, unused = file_list_question(question), set(state.get("left_out_doc_ids", []))
    if asked in FROM_CATALOG:
        found, pictures = docs, None
        if asked == "pictured":
            pictures = Counter(f["doc_id"] for f in await metadata_store.list_figures([d.doc_id for d in docs]))
            found = [d for d in docs if pictures[d.doc_id]]
        trace.status, trace.row_count = "ran", len(found)
        return {"retrieved_chunks": [], "sql_results": [], "structured_trace": trace.to_dict(),
                "file_listing": _file_listing(found, docs, dataset_names, unused, filtered=asked != "all", pictures=pictures),
                "retrieval_attempts": attempts}
    rows = []
    try:
        con = build_catalog_connection(docs, dataset_names, datasets, categories)
        try:
            trace.sql = generate_sql(CATALOG_SCHEMA, question, generate_fn=generate_fn)
            if asked:  # Models like to add this one, and a list of files is complete.
                trace.sql = re.sub(r"\s+LIMIT\s+100\s*;?\s*$", "", trace.sql, flags=re.I)
            rows = execute_duckdb_sql(con, trace.sql, allowed_tables=_ALLOWED)
            rows = _json_safe_rows(rows)
            trace.status = "ran"
            trace.rows = rows
            trace.row_count = len(rows)
            trace.sample_rows = rows[:5]
        finally:
            con.close()
    except Exception as e:
        trace.status = "error"
        trace.fell_back = True
        trace.error = str(e)
        logger.warning("Metadata catalog SQL failed: %s", e)

    from src.agent.strategies.structured import stopped_early
    note = stopped_early(trace.sql, rows, question)
    warnings = [note] if note else []
    by_id = {d.doc_id: d for d in docs}
    if asked and all(r.get("doc_id") in by_id for r in rows):
        found = [by_id[i] for i in dict.fromkeys(r["doc_id"] for r in rows)]
        # A search for a subject only sees the catalog, not the documents.
        searched = " ".join(re.split(r"\bwhere\b", trace.sql.lower())[1:])
        by_topic = bool(re.search(r"\b(?:summary|tags)\b", searched)
                        or "filename" in searched and re.search(r"\b(?:about|on|related)\b", question, re.I))
        return {"retrieved_chunks": [], "sql_results": rows, "structured_trace": trace.to_dict(),
                "file_listing": _file_listing(found, docs, dataset_names, unused, filtered=True, by_topic=by_topic,
                                              failed=trace.status != "ran"),
                "retrieval_attempts": attempts, "warnings": warnings}
    if trace.status == "ran" and rows:
        return {"retrieved_chunks": _citations_from_rows(rows, docs),
                "sql_results": rows, "structured_trace": trace.to_dict(),
                "retrieval_attempts": attempts, "warnings": warnings}

    # Fallback: prose snapshot so we answer "what I can see" instead of "no data".
    trace.fell_back = True
    return {"retrieved_chunks": [_catalog_snapshot_chunk(docs, dataset_names)],
            "sql_results": [], "structured_trace": trace.to_dict(),
            "retrieval_attempts": attempts}
