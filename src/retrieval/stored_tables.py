"""Tables that are stored apart from the page text, as source text to read, quote and cite.

A table's rows are searched through generated sentences, one passage per row. What an
answer gets is the table itself, under the identity of its best matching row, so that
the source can be opened like any other passage.
"""
import asyncio
import logging
import re
from contextlib import closing
from dataclasses import dataclass

from src.agent.state import chunk_key
from src.ingestion.tabular_store import DUCKDB_DATABASE, _to_number, duckdb_table_name, table_source
from src.retrieval.models import RetrievedChunk

logger = logging.getLogger(__name__)

UNREADABLE = "The tables stored from the documents could not be read in full, so details from them may be missing."


def only_matching_rows(shown: int, table: str, of: int) -> str:
    return f"Only the {shown} rows that match the question best were used from {table}. It has {of:,} rows."


_SHARE = 0.2  # of the text for one answer: what all tables together may take up


@dataclass
class StoredTable:
    schema: object
    doc_id: str
    passages: list[RetrievedChunk]  # the indexed passage of each row
    lines: list[str]                # each row, as the document writes it

    @property
    def header(self) -> str:
        return " | ".join(c.name.replace("_", " ") for c in self.schema.columns)

    def as_source(self, scores: dict, room: int) -> RetrievedChunk:
        """The whole table, or only the rows that were found (``scores``) if it doesn't fit."""
        best = max(self.passages, key=lambda p: scores.get(chunk_key(p), 0.0))
        lines, shown, note = self.lines, self.passages, None
        if len(self.header) + sum(len(line) + 1 for line in lines) > room:
            found = [(p, line) for p, line in zip(self.passages, self.lines) if chunk_key(p) in scores]
            shown, lines = [p for p, _ in found], [line for _, line in found]
            note = f"{len(lines)} of its {len(self.lines):,} rows"
        pages = [p.metadata.page for p in shown if p.metadata.page is not None]
        return RetrievedChunk(
            text=best.text, score=scores.get(chunk_key(best), best.score), original="\n".join([self.header, *lines]),
            metadata=best.metadata.model_copy(update={
                "caption": self.schema.description, "source_locator": note,
                "page": min(pages, default=None), "page_end": max(pages, default=None)}))


def _numbers(text: str) -> set:
    return {_to_number(n) for n in re.findall(r"-?[\d.,]*\d", text)}


def _holds(passage: str, row, columns) -> bool:
    """Whether a passage was made from this row."""
    numbers = _numbers(passage)
    return all(value is None or (value in numbers if column.dtype == "DOUBLE" else str(value).strip() in passage)
               for column, value in zip(columns, row))


def _row_passages(rows, passages, schema) -> list[RetrievedChunk]:
    """The passage of each row. They were stored together, in the order of the rows."""
    mine = [p for p in passages if p.text.startswith(schema.description + " — ")]
    for start in range(len(mine) - len(rows) + 1):
        if all(_holds(p.text, row, schema.columns) for p, row in zip(mine[start:], rows)):
            return mine[start:start + len(rows)]
    return []


def _written(value, column, columns, passage: str) -> str:
    """A cell as the document has it. A stored number has lost its "$" or "%", and a word
    in a column of numbers was not stored at all, but the row's passage has both."""
    if column.dtype != "DOUBLE":
        return " ".join(str(value or "").split())
    names = "|".join(re.escape(name) for c in columns for name in (c.description, c.name) if name)
    own = "|".join(re.escape(name) for name in (column.description, column.name) if name)
    found = re.search(rf"(?:^|— |, |: |; )(?:{own})(?:=| is )(.+?)(?=$|(?:, |: |; )(?:{names})(?:=| is ))", passage)
    text = found[1] if found and found[1] != "(not specified)" else ""
    if value is None or _to_number(text) == value:
        return text
    return str(int(value)) if value == int(value) else str(value)


def _read(con, schema, doc_id, passages) -> StoredTable | None:
    rows = con.execute('SELECT * FROM "' + schema.table.replace('"', '""') + '" ORDER BY rowid').fetchall()
    own = _row_passages(rows, passages, schema) if rows else []
    if not own:
        logger.warning("The rows of table %s don't match its passages", schema.table)
        return None
    return StoredTable(schema, doc_id, own, [
        " | ".join(_written(v, c, schema.columns, p.text) for v, c in zip(row, schema.columns))
        for row, p in zip(rows, own)])


def _tables_of(doc_id, schemas, vector_store, found=None) -> list[StoredTable]:
    """A document's tables, or only those that may hold one of the ``found`` rows."""
    from src.ingestion import tabular_store

    own = [s for s in schemas if s.table.startswith(duckdb_table_name(doc_id, ""))
           and (found is None or any(row.text.startswith(s.description + " — ") for row in found))]
    if not own:
        return []
    passages = vector_store.get_chunks_by_doc(doc_id, None, "table_row")
    with closing(tabular_store.connect_tabular(read_only=True)) as con:
        return [t for s in own if (t := _read(con, s, doc_id, passages))]


def _readable(schema_registry, state) -> list:
    """The tables this person may see, in the documents this question is about."""
    from src.retrieval.query_scope import scoped_schemas
    if schema_registry is None:
        return []
    return [s for s in scoped_schemas(schema_registry, state) if s.database == DUCKDB_DATABASE]


def _room() -> int:
    from src.config import settings
    return int(settings.llm_max_context * _SHARE)


async def document_tables(doc_id, state, vector_store, schema_registry) -> list[RetrievedChunk]:
    """The tables of one document that are short enough to read whole."""
    schemas = _readable(schema_registry, state)
    tables = await asyncio.to_thread(_tables_of, doc_id, schemas, vector_store) if schemas else []
    return [c for t in tables if not (c := t.as_source({}, _room())).metadata.source_locator]


async def _matching_rows(questions, state, vector_store) -> list[RetrievedChunk]:
    """The rows that fit the question or one of its parts, best first."""
    from src.ingestion.embedder import embed_texts
    vectors = await asyncio.to_thread(embed_texts, questions, "query")
    results = await asyncio.gather(*[asyncio.to_thread(
        vector_store.hybrid_search_reranked, vector=vector, text_query=question, user_groups=state.get("user_groups", []),
        top_k=20, tier="table_row", doc_ids=state.get("allowed_doc_ids")) for question, vector in zip(questions, vectors)])
    best = {}
    for rows in results:
        enough = max(0.3 * max((r.score for r in rows), default=0.0), 0.01)
        for row in rows:
            if row.score >= enough and row.score > getattr(best.get(chunk_key(row)), "score", 0.0):
                best[chunk_key(row)] = row
    return sorted(best.values(), key=lambda r: -r.score)


async def add_stored_tables(result, questions, state, vector_store, schema_registry) -> None:
    """Add the tables that fit the question to what a search of the page text found."""
    schemas = _readable(schema_registry, state)
    if not schemas:
        return
    chunks = result.get("retrieved_chunks", [])
    rows, tables, warnings = [], [], []
    try:
        rows = await _matching_rows(questions, state, vector_store)
        for doc_id in dict.fromkeys(r.metadata.doc_id for r in rows):
            found = [r for r in rows if r.metadata.doc_id == doc_id]
            tables += await asyncio.to_thread(_tables_of, doc_id, schemas, vector_store, found)
    except Exception:
        logger.exception("Stored tables could not be read")
        warnings.append(UNREADABLE)

    scores = {chunk_key(r): r.score for r in rows}
    tables = [t for t in tables if any(chunk_key(p) in scores for p in t.passages)]
    tables.sort(key=lambda t: -max(scores.get(chunk_key(p), 0.0) for p in t.passages))
    already = {(c.metadata.doc_id, c.original) for c in chunks if c.original and not c.whole}  # behind the notes of a broad question
    queried = ((result.get("structured_trace") or {}).get("sql") or "").lower() if result.get("sql_results") else ""
    room, added, shown_whole = _room(), [], set()
    for table in tables:
        source = table.as_source(scores, room)
        room -= len(source.original)
        if not source.metadata.source_locator:
            shown_whole |= {chunk_key(p) for p in table.passages}
        if (table.doc_id, source.original) in already:
            continue
        added.append(source)
        if source.metadata.source_locator and table.schema.table not in queried:
            name = table_source(table.schema.table[len(duckdb_table_name(table.doc_id, "")):])[0]
            shown = source.original.count("\n")
            warnings.append(only_matching_rows(shown, f"{source.metadata.filename}, {name}", len(table.lines)))

    # The sentences about a table's rows give way to the table, unless it could not be read.
    replaced = shown_whole | {chunk_key(c) for c in added}
    leading = {(c.metadata.doc_id, c.original) for c in added}  # not once more with the rest of its file
    chunks = [c for c in chunks if (c.metadata.doc_id, c.original) not in leading
              and (c.original or chunk_key(c) not in replaced)] + added
    known = {chunk_key(c) for c in chunks} | {chunk_key(p) for t in tables for p in t.passages}
    result["retrieved_chunks"] = chunks + [r for r in rows if chunk_key(r) not in known]
    result["technical_context_keys"] = [*result.get("technical_context_keys", []), *[repr(chunk_key(c)) for c in added]]
    if warnings:
        result["warnings"] = [*result.get("warnings", []), *warnings]
    if added:
        logger.info("Stored tables: %d added for %d matching rows", len(added), len(rows))
