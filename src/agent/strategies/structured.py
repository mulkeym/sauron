"""Structured retrieval shared across strategies: text-to-SQL against the
tabular DuckDB store plus retrievable row narratives.

`structured_sql_rows` is the SQL core used by both `retrieve_analytical` and
the SWEEP branch. `tables_relevant_to` is a cheap (no-LLM) gate. `retrieve_structured`
combines them, fail-open, for the SWEEP strategy.
"""
import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field

from src.generation.llm_client import generate
from src.ingestion.embedder import embed_query, embed_texts
from src.agent.strategies.hint_resolver import resolve_hints
from src.retrieval.feedback import get_feedback_boosts, apply_feedback_boosts_to_chunks

logger = logging.getLogger(__name__)

TEXT_TO_SQL_PROMPT = """You are a SQL query generator. Given a natural language question and database schema, generate a single SELECT query.

Rules:
- Output ONLY the SQL query, no explanation
- Only use tables and columns from the provided schema
- Use the table name exactly as given, with no database/schema prefix
- Always use SELECT (never INSERT, UPDATE, DELETE, DROP, etc.)
- Keep queries simple and correct

Using column values and codes:
- A column may list its allowed values. Codes are often annotated as `CODE (meaning)`
  (e.g. `TU (Tucson-Nogales, AZ)`). When the question names a place, category, or
  entity, match it to the corresponding `(meaning)` and filter on the CODE itself,
  not the human-readable name.
- Apply any `Notes:` guidance shown for a table or column when choosing values.
- If the exact value the user named is not in the list, do NOT refuse — choose the
  closest applicable code, or a catch-all / "rest" / total category if the values
  or notes indicate one.

Choosing which columns to return:
- Return enough columns that each row is self-explanatory. ALWAYS include the
  identifying / label columns that say WHICH entity a row describes (e.g. name,
  code, grade, category, locality, year/date) — not only the numeric measure
  columns. A reader who sees only the measures cannot tell the rows apart.
- When in doubt, prefer the narrowest set of columns that answers the question over returning everything; never select more columns than the answer needs.

Values must come from the tables:
- Never type a value into the SELECT list as if it were data (like 'fibre' AS uplink or 12 AS page),
  and never rename a column to something it does not hold.
- To say which table a row is from, use that table's exact name as the value.

If no table has a column for what the question asks, output exactly NO_TABLE. The answer is then
looked up in the documents instead. In every other case return your single best-effort SELECT query.
Never refuse because a value is unclear or unlisted, never apologize, and never output prose.

Schema:
{schema}"""


_SQL_START = re.compile(r"(?is)\b(?:WITH|SELECT)\b")
NO_TABLE = "NO_TABLE"  # the model's reply when no table holds what was asked


def _extract_sql(response: str) -> str:
    """Pull the SQL statement out of an LLM response that may wrap it in prose
    and/or markdown code fences. Prefers the LAST fenced code block (models often
    emit their final answer last); within the chosen text, starts at the first
    WITH/SELECT keyword so leading prose is dropped. Falls back to the stripped
    response. Defends against the observed failure where the model hedges in prose
    and then emits a ```sql block — the old strip-only logic passed that whole blob
    to DuckDB and the query errored."""
    text = response.strip()
    fences = re.findall(r"```(?:sql)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates = [f.strip() for f in fences if f.strip()]
    block = candidates[-1] if candidates else text
    m = _SQL_START.search(block)
    if not m and NO_TABLE in text:
        return NO_TABLE
    if not m:
        # No SELECT/WITH anywhere — this is prose (e.g. leaked reasoning that ran
        # out of tokens before committing to a query), not SQL. Return "" so the
        # executor rejects it cleanly and the repair loop retries, rather than
        # passing reasoning text to DuckDB.
        return ""
    block = block[m.start():]
    return block.strip().strip("`").removeprefix("sql\n").removeprefix("sql").strip()


def _effective_sql_budget() -> int:
    """Char budget for a SQL result before it counts as too large. Capped at
    65% of the model context so it always leaves room for the rest of the
    synthesis context even if the knob is set high."""
    from src.config import settings
    return min(settings.sql_result_budget_chars, int(settings.llm_max_context * 0.65))


def _classify_sql_result(rows: list[dict]) -> str:
    """Label a SQL result for the repair loop. One of:
    'empty' | 'degenerate' | 'too_large' | 'satisfactory'.
    Errors are handled separately (the query raised), not here."""
    if not rows:
        return "empty"
    if all(v is None for r in rows for v in r.values()):
        return "degenerate"
    if len(json.dumps(rows, default=str)) > _effective_sql_budget():
        return "too_large"
    return "satisfactory"


_NUMBER_WORDS = dict(zip("two three four five six seven eight nine ten twelve twenty".split(),
                         (2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 20), strict=True))


def stopped_early(sql: str, rows: list[dict], question: str) -> str | None:
    """A note for the answer if the query's LIMIT can have left rows out unasked."""
    limit = re.search(r"(?i)\blimit\s+(\d+)\s*;?\s*$", sql or "")
    if not limit or len(rows) < int(limit[1]) or len(rows) < 2:
        return None
    asked = {int(n) for n in re.findall(r"\b\d+\b", question)}
    asked |= {n for word, n in _NUMBER_WORDS.items() if re.search(rf"(?i)\b{word}\b", question)}
    return None if int(limit[1]) in asked else f"The table query stopped at {len(rows)} rows, so there may be more."


def _repair_feedback(verdict: str, *, rows: list[dict], sql: str, question: str,
                     error: str = "", judge_reason: str = "") -> str:
    """Failure-specific guidance appended to the next text-to-SQL attempt."""
    if verdict == "too_large":
        chars = len(json.dumps(rows, default=str))
        base = (f"Your previous query returned {len(rows)} rows (~{chars} chars), too large "
                f"to use. Rewrite it to summarize/aggregate (MIN/MAX/AVG with GROUP BY on "
                f"low-cardinality columns) or scope it more tightly with WHERE/LIMIT, while "
                f"still answering the question.")
    elif verdict == "empty":
        base = ("Your previous query returned no rows. Your filter or a column name may be "
                "wrong — loosen the filter, check the column names, or pick the closest "
                "available value.")
    elif verdict == "degenerate":
        base = ("Your previous query returned only NULLs. The selected columns are probably "
                "wrong for this question — choose different columns.")
    elif verdict == "error":
        base = f"Your previous query failed to run: {error}. Fix the SQL."
    else:
        base = "Improve the previous query to better answer the question."
    parts = [base, f"Previous SQL: {sql}"]
    if judge_reason:
        parts.append(f"It also does not answer the question well because: {judge_reason}.")
    parts.append(f"Question: {question}")
    return "\n".join(parts)


def _wide_table_steering(con, schemas) -> str:
    """Pre-flight: for each candidate table, estimate rows*cols. If any exceeds
    the configured cell threshold, return a steering block telling the model to
    aggregate/scope rather than SELECT *. Returns '' when no table is wide.
    Never raises — a missing/unreadable table is simply skipped."""
    from src.config import settings
    wide = []
    for s in schemas:
        try:
            nrows = con.execute(f'SELECT COUNT(*) FROM "{s.table}"').fetchone()[0]
        except Exception:
            continue
        ncols = len(s.columns)
        if nrows * ncols > settings.sql_wide_table_cell_threshold:
            wide.append(f'{s.table} (~{nrows} rows x {ncols} cols)')
    if not wide:
        return ""
    first = wide[0].split(" ")[0]  # a representative wide table name for the example
    return ("\nNOTE: " + "; ".join(wide) + " — returning every row is rarely what's wanted. "
            "The most useful answer is usually an aggregation — for example "
            f"`SELECT grade, MIN(annual1), MAX(annual10) FROM {first} GROUP BY grade`. "
            "Aggregate the measure columns over the low-cardinality identifying columns "
            "(e.g. grade, locality). Only return raw rows if the question genuinely asks "
            "for specific records.")


_JUDGE_PROMPT = """You check whether SQL result rows answer a user's question.
Respond with ONLY a JSON object: {"helpful": true|false, "reason": "<short reason if not helpful>"}.
Mark helpful=false only when the rows clearly do not address the question (wrong entity,
wrong columns, off-topic). If they plausibly answer it, mark helpful=true."""


def _relevance_judge(gen, question: str, rows: list[dict]) -> tuple[bool, str]:
    """Ask the LLM whether a sample of rows answers the question. Fail-open:
    any parse/LLM problem returns (True, '') so we never block on the judge."""
    sample = json.dumps(rows[:5], default=str)
    try:
        raw = gen(system_prompt=_JUDGE_PROMPT,
                  user_prompt=f"Question: {question}\nResult rows (sample): {sample}",
                  temperature=0.0, max_tokens=256)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(m.group(0)) if m else {}
        return bool(data.get("helpful", True)), str(data.get("reason", "") or "")
    except Exception:
        return True, ""


@dataclass
class StructuredLookupTrace:
    """Per-query record of the structured/SQL retrieval attempt, for the
    playground 'Structured Lookup' step. ``rows`` is the transient full result
    set (used to populate sql_results); it is excluded from ``to_dict``."""
    query_type: str
    gate: list | None = None            # list of [table, score, passed]; None when no gate (analytical)
    sql: str = ""
    schema_context: str = ""            # column meanings + value glossary for the queried table(s); fed to the synthesizer so it can interpret the raw rows
    status: str = "ran"                 # "ran" | "skipped" | "error"
    skip_reason: str = ""
    error: str = ""
    row_count: int = 0
    sample_rows: list = field(default_factory=list)
    fell_back: bool = False
    rows: list = field(default_factory=list, repr=False)

    def to_dict(self) -> dict:
        return {
            "query_type": self.query_type,
            "gate": self.gate,
            "sql": self.sql,
            "schema_context": self.schema_context,
            "status": self.status,
            "skip_reason": self.skip_reason,
            "error": self.error,
            "row_count": self.row_count,
            "sample_rows": self.sample_rows,
            "fell_back": self.fell_back,
        }


_TABLE_ROUTER_PROMPT = """You select which database tables are needed to answer a question.
You are given a catalog of tables (name, description, columns).

Rules:
- Return ONLY a JSON array of the table names needed to answer the question.
- Choose the FEWEST tables that can answer it — usually 1-3, never more than {max_selected}.
- Use the table names exactly as written in the catalog.
- If several tables look equally relevant, prefer the most specific matches.
- If NONE of the tables actually contain data that answers the question, return an
  empty array []. Do NOT force a loosely-related table — a table that merely shares
  a column type (e.g. has some date or agency column) is NOT a match unless its
  subject matches the question.
- Output JSON only, no explanation. Example: ["table_a", "table_b"] or []"""


def _compact_catalog(schemas) -> str:
    """One line per table: name, description, column names. NO distinct-value
    dumps — this keeps the routing prompt small so it scales to large corpora."""
    lines = []
    for s in schemas:
        cols = ", ".join(c.name for c in s.columns)
        desc = (s.description or "").strip()
        lines.append(f"- {s.table}: {desc} | columns: {cols}")
    return "\n".join(lines)


def _parse_table_names(raw: str):
    """Extract a JSON array of table-name strings from an LLM response.

    Returns ``None`` when no JSON array is present / it won't parse (a garbled
    response — caller should fail open). Returns a list (possibly EMPTY) when an
    array parsed: an empty list is an explicit decline ("no relevant table")."""
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    return [str(x).strip() for x in data if isinstance(x, str)]


def _embedding_top_k(question: str, schemas, k: int,
                     embed_query_fn=None, embed_texts_fn=None) -> list:
    """Top-k tables by embedding similarity — pure ranking, no threshold. Used
    both for the Stage-1 pre-rank and as the fail-open fallback so we never send
    the whole corpus to the SQL prompt. Fail-open: on any embedding error,
    return the first k schemas unchanged."""
    if k <= 0:
        return []
    try:
        scored = tables_relevant_scored(
            question, schemas, threshold=float("-inf"),
            embed_query_fn=embed_query_fn, embed_texts_fn=embed_texts_fn)
        ranked = sorted(scored, key=lambda t: t[1], reverse=True)
        return [s for s, _score, _passed in ranked[:k]]
    except Exception:
        return list(schemas)[:k]


def select_relevant_tables(question: str, schemas, *, generate_fn=None,
                           embed_query_fn=None, embed_texts_fn=None) -> list:
    """Multi-turn table router: narrow a (possibly huge) set of candidate tables
    to the few needed to answer ``question``, so the downstream text-to-SQL
    schema prompt stays bounded regardless of corpus size.

    Stage 1 (cheap, no LLM): if the compact catalog would exceed the budget,
    embedding-rank the candidates down to what fits.
    Stage 2 (one LLM turn): present the compact catalog (names + descriptions +
    column names, no value dumps) and ask which tables are needed.

    Fail-open everywhere: a small corpus, a disabled flag, or an unusable router
    response all resolve to a BOUNDED set (passthrough when already small, else a
    bounded embedding top-K) — never the entire corpus."""
    from src.config import settings
    if not schemas:
        return []
    max_selected = settings.sql_table_routing_max_selected
    # Already small enough, or routing disabled -> nothing to narrow.
    if not settings.sql_table_routing_enabled or len(schemas) <= max_selected:
        return list(schemas)

    # Stage 1: keep the routing catalog within budget.
    candidates = list(schemas)
    catalog = _compact_catalog(candidates)
    budget = settings.sql_table_routing_catalog_budget_chars
    if len(catalog) > budget:
        avg = max(1, len(catalog) // len(candidates))
        fit = max(max_selected, budget // avg)
        candidates = _embedding_top_k(question, candidates, fit,
                                      embed_query_fn, embed_texts_fn)
        catalog = _compact_catalog(candidates)

    # Stage 2: LLM routing turn.
    gen = generate_fn or generate
    try:
        raw = gen(
            system_prompt=_TABLE_ROUTER_PROMPT.format(max_selected=max_selected),
            user_prompt=f"Question: {question}\n\nTables:\n{catalog}",
            temperature=0.0,
            max_tokens=512,
        )
        names = _parse_table_names(raw)
        if names is not None:
            by_name = {s.table: s for s in candidates}
            selected = [by_name[n] for n in names if n in by_name][:max_selected]
            if selected:
                logger.info("Table router selected %d/%d tables: %s",
                            len(selected), len(schemas), [s.table for s in selected])
                return selected
            if not names:
                # Explicit empty array: the model judged no table relevant.
                # Honour the decline so the structured path skips, rather than
                # forcing an irrelevant table via fail-open.
                logger.info("Table router declined for %r (no relevant table)", question)
                return []
            # Names given but none matched the catalog -> treat as garbled, fail open.
    except Exception as e:
        logger.warning("Table router failed (%s); falling back to embedding top-K", e)

    # Fail-open: bounded top-K, never the whole corpus.
    return _embedding_top_k(question, candidates, max_selected,
                            embed_query_fn, embed_texts_fn)


def generate_sql(schema_prompt: str, question: str, generate_fn=None,
                 *, extra_user_context: str = "", temperature: float = 0.0,
                 thinking: bool = False) -> str:
    """LLM text-to-SQL for one question + rendered schema prompt; returns the
    extracted SQL string (robust to prose/code-fence wrapping). ``extra_user_context``
    carries pre-flight steering or retry feedback; ``temperature`` is raised on
    retries; ``thinking`` enables model reasoning for this generation. ``thinking``
    is forwarded to ``gen`` only when True so non-thinking stubs stay compatible."""
    gen = generate_fn or generate
    extra_kwargs = {"thinking": True} if thinking else {}
    raw = gen(
        system_prompt=TEXT_TO_SQL_PROMPT.format(schema=schema_prompt),
        user_prompt=f"Question: {question}{extra_user_context}",
        temperature=temperature,
        max_tokens=2048,
        **extra_kwargs,
    )
    sql = _extract_sql(raw)
    logger.info("Text-to-SQL for %r -> %s", question, sql)
    return sql


def run_sql(con, sql: str, allowed_tables: set) -> list[dict]:
    """Execute SELECT-only SQL against the tabular DuckDB, restricted to
    ``allowed_tables``. Raises on blocked/invalid SQL or execution error."""
    from src.ingestion.tabular_store import execute_duckdb_sql
    rows = execute_duckdb_sql(con, sql, allowed_tables=allowed_tables)
    logger.info("Text-to-SQL returned %d row(s)", len(rows))
    return rows


class NoAnswerableSql(Exception):
    """Raised when text-to-SQL never produced a runnable SELECT across all
    attempts — i.e. the model judged that none of the available tables can answer
    the question (it returned prose / no SELECT). This is a clean SKIP, not an
    error: callers should fall back to document retrieval, not surface a SQL-guard
    message like 'Only SELECT queries are allowed'."""


@dataclass
class SqlFitResult:
    """Outcome of the gate + bounded repair loop."""
    sql: str
    rows: list = field(default_factory=list)
    attempts: int = 0
    verdict: str = "satisfactory"


def _generate_run_fit(con, question: str, schemas, *, hints=None, generate_fn=None) -> SqlFitResult:
    """Pre-flight wide-table gate, then a bounded generate->run->classify loop.
    Returns the first satisfactory result, or the best valid (non-error) result
    after exhausting retries. Raises only if EVERY attempt errored (no valid
    result was ever produced) so callers' existing error paths still engage.

    Uses one read-only connection supplied by the caller. Synchronous."""
    from src.config import settings
    from src.ingestion.tabular_store import schema_prompt_with_values, typed_in_values
    gen = generate_fn or generate
    allowed = {s.table for s in schemas}
    base_schema_prompt = schema_prompt_with_values(
        schemas, con, hints=hints, max_total_chars=settings.sql_schema_prompt_budget_chars)
    steering = _wide_table_steering(con, schemas)
    thinking = bool(steering) and settings.sql_thinking_on_wide_table

    best = None            # (sql, rows) best valid result seen
    best_verdict = "error"
    extra = steering       # first attempt carries the gate steering
    last_error = ""
    produced_sql = False   # did any attempt yield a runnable SELECT?
    max_attempts = settings.sql_repair_max_retries + 1

    for attempt in range(max_attempts):
        temperature = 0.0 if attempt == 0 else 0.3
        sql = ""
        try:
            sql = generate_sql(base_schema_prompt, question, generate_fn=gen,
                               extra_user_context=extra, temperature=temperature,
                               thinking=thinking)
            if not sql.strip():
                # The model returned no SELECT (prose / a refusal). Don't run it
                # through the executor — that yields the misleading "Only SELECT
                # queries are allowed". Nudge for a query and retry.
                last_error = "no SQL statement was produced"
                extra = ("\nYou did not output a SQL query. Output a single SELECT "
                         "against the schema above, or nothing can run.")
                continue
            if sql == NO_TABLE:
                raise NoAnswerableSql("The model found no table that holds the answer.")
            typed = typed_in_values(con, sql)
            if typed:
                logger.info("Text-to-SQL typed in values instead of reading them: %s", typed)
                last_error = "the query made up its own values"
                extra = ("\nYour previous query typed in " + ", ".join(f"{v!r} for {k}" for k, v in typed.items())
                         + f" instead of reading a column.\nPrevious SQL: {sql}\nReturn only what the tables hold. "
                         f"If they have no column for what the question asks, output exactly {NO_TABLE}.")
                continue
            produced_sql = True
            rows = run_sql(con, sql, allowed)
        except NoAnswerableSql:
            raise
        except Exception as e:
            last_error = str(e)
            verdict = "error"
            extra = "\n" + _repair_feedback("error", rows=[], sql=sql,
                                            question=question, error=last_error)
            continue

        verdict = _classify_sql_result(rows)
        if verdict == "satisfactory":
            return SqlFitResult(sql=sql, rows=rows, attempts=attempt + 1, verdict=verdict)

        best = (sql, rows)          # valid but unsatisfactory — keep as fallback
        best_verdict = verdict
        if attempt < max_attempts - 1:
            reason = ""
            if settings.sql_relevance_judge_enabled:
                helpful, reason = _relevance_judge(gen, question, rows)
                if helpful:
                    reason = ""
            extra = "\n" + _repair_feedback(verdict, rows=rows, sql=sql,
                                            question=question, judge_reason=reason)

    if best is not None:
        return SqlFitResult(sql=best[0], rows=best[1], attempts=max_attempts, verdict=best_verdict)
    if not produced_sql:
        # The model never committed to a SELECT — no table can answer this.
        # A clean skip, not an error (callers fall back to document retrieval).
        raise NoAnswerableSql(
            "No available table contained data relevant to the question.")
    exc = RuntimeError(f"text-to-SQL produced no valid query: {last_error}")
    exc.last_sql = sql  # type: ignore[attr-defined]  # caller can surface this in the trace
    raise exc


UNREAD_COLUMNS = "The table also has these columns, but this query did not read them"


def _unread_columns(sql: str, rows: list[dict], schemas) -> list[str]:
    """Columns of the queried tables that the query neither returned nor used. A query reads
    only what the question needs, so without this an answer can call the rest unknown."""
    returned = set(rows[0]) if rows else set()
    names = dict.fromkeys(c.name for s in schemas for c in s.columns)
    return [n for n in names if n not in returned and not re.search(rf"(?i)\b{re.escape(n)}\b", sql)]


def run_structured_lookup(question: str, schemas, query_type: str,
                          gate: list | None = None, generate_fn=None, hints=None) -> StructuredLookupTrace:
    """Generate + run SQL (with the bounded repair loop) and capture a full trace.
    Never raises: a failure is recorded as status='error' (with the SQL, if
    generated) and fell_back=True so the caller can fall back. Sync (run via
    asyncio.to_thread from async callers)."""
    from src.ingestion.tabular_store import (
        connect_tabular, schema_context_for_synthesis)
    trace = StructuredLookupTrace(query_type=query_type, gate=gate)
    if not schemas:
        # No table to query (e.g. the router declined — none relevant). Clean
        # skip; no connection or LLM call needed.
        trace.status = "skipped"
        trace.skip_reason = "No table is relevant to this question."
        trace.fell_back = True
        return trace
    con = connect_tabular(read_only=True)
    try:
        fit = _generate_run_fit(con, question, schemas, hints=hints, generate_fn=generate_fn)
        trace.sql = fit.sql
        # Carry the meaning of the queried table(s) forward to the synthesizer.
        referenced = [s for s in schemas if s.table in fit.sql] or list(schemas)
        trace.schema_context = schema_context_for_synthesis(referenced, hints=hints)
        if fit.rows and (unread := _unread_columns(fit.sql, fit.rows, referenced)):
            trace.schema_context += f"\n\n{UNREAD_COLUMNS}: " + ", ".join(unread)
        trace.status = "ran"
        trace.rows = fit.rows
        trace.row_count = len(fit.rows)
        trace.sample_rows = fit.rows[:5]
    except NoAnswerableSql as e:
        # Not an error: text-to-SQL judged no table can answer this. Record a
        # clean skip so the playground shows it as such, and fall back.
        trace.status = "skipped"
        trace.skip_reason = str(e)
        trace.fell_back = True
    except Exception as e:
        trace.status = "error"
        trace.error = str(e)
        trace.fell_back = True
        # Surface the last-attempted SQL even on all-error runs so callers can log it.
        if not trace.sql:
            trace.sql = getattr(e, "last_sql", "")
    finally:
        con.close()
    return trace


def structured_sql_rows(question: str, schemas, generate_fn=None, hints=None) -> list[dict]:
    """Generate SQL (with the bounded repair loop) and run it against the tabular
    DuckDB, restricted to ``schemas`` as the allowlist. One read-only connection;
    raises only if no valid query could be produced. Synchronous (run via
    ``asyncio.to_thread`` from async callers)."""
    from src.ingestion.tabular_store import connect_tabular
    con = connect_tabular(read_only=True)
    try:
        fit = _generate_run_fit(con, question, schemas, hints=hints, generate_fn=generate_fn)
        return fit.rows
    finally:
        con.close()


RELEVANCE_THRESHOLD = 0.30  # permissive: bias toward attempting SQL (a false positive just costs one try)


def relevance_threshold() -> float:
    """How similar a table must be to the question. The limit was measured with nomic, and every
    embedding model has a scale of its own. With another one, the table router decides alone."""
    from src.ingestion.embedder import model_family
    return RELEVANCE_THRESHOLD if model_family() == "nomic" else -1.0


def _cosine(a, b) -> float:
    if len(a) != len(b):
        return 0.0  # dimension mismatch -> treat as unrelated
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _table_text(schema) -> str:
    cols = ", ".join(c.name for c in schema.columns)
    return f"{schema.table}. {schema.description}. Columns: {cols}"


def tables_relevant_scored(question: str, schemas, threshold: float | None = None,
                           embed_query_fn=None, embed_texts_fn=None) -> list:
    """Score every ACL-filtered table against the question. Returns
    ``[(schema, score, passed), ...]`` so callers can show all scores (the gate)
    and pick the passers. No-LLM; ``embed_*_fn`` injectable for tests."""
    if not schemas:
        return []
    threshold = relevance_threshold() if threshold is None else threshold
    eq = embed_query_fn or embed_query
    et = embed_texts_fn or embed_texts
    qv = eq(question)
    tvs = et([_table_text(s) for s in schemas])
    scored = [(s, _cosine(qv, tv)) for s, tv in zip(schemas, tvs)]
    return [(s, c, c >= threshold) for s, c in scored]


def tables_relevant_to(question: str, schemas, threshold: float | None = None,
                       embed_query_fn=None, embed_texts_fn=None) -> list:
    """Cheap, no-LLM gate: tables whose text is embedding-similar above
    ``threshold``. Thin wrapper over ``tables_relevant_scored``."""
    return [s for s, _score, passed in tables_relevant_scored(
        question, schemas, threshold, embed_query_fn, embed_texts_fn) if passed]


async def resolve_hints_for_schemas(schemas, hint_store, metadata_store) -> dict:
    """Map each schema's table name -> ResolvedHints, by finding its owning
    document (table name prefix == duckdb_table_name(doc_id, "")) and resolving
    that document's category/dataset-scoped hints. Fail-open: returns {} on any
    error; tables with no owning doc or no hints are omitted."""
    from src.ingestion.tabular_store import duckdb_table_name
    try:
        docs = await metadata_store.list_documents()
    except Exception:
        return {}
    out = {}
    for s in schemas:
        owner = next((d for d in docs if s.table.startswith(duckdb_table_name(d.doc_id, ""))), None)
        if owner is None:
            continue
        rh = resolve_hints(s, owner, hint_store)
        if rh.column_glossaries or rh.column_notes or rh.table_notes:
            out[s.table] = rh
    return out


LOOKUP_FAILED = "The lookup in spreadsheet tables failed, so figures from them may be missing."


async def retrieve_structured(state, vector_store, schema_registry) -> dict:
    """Gated structured retrieval for the SWEEP branch. Returns exact SQL rows +
    top-k row-narrative chunks when a registered table is relevant, plus a
    ``structured_trace`` describing the decision/SQL/result. Fail-open: gate or
    registry errors yield {} (RAG-only sweep)."""
    question = state["question"]
    user_groups = state["user_groups"]

    try:
        from src.retrieval.query_scope import scoped_schemas
        schemas = scoped_schemas(schema_registry, state)
        scored = tables_relevant_scored(question, schemas)
    except Exception:
        return {}   # gate/registry error -> RAG-only sweep (fail-open)

    gate = [[s.table, round(score, 3), passed] for s, score, passed in scored]
    relevant = [s for s, _score, passed in scored if passed]

    if not relevant:
        if gate:  # tables existed but none cleared the threshold -> a visible "skipped" decision
            trace = StructuredLookupTrace(
                query_type="sweep", gate=gate, status="skipped",
                skip_reason=f"no table >= {RELEVANCE_THRESHOLD} relevance")
            return {"structured_trace": trace.to_dict()}
        return {}

    # Route a large set of gate-passers down to the relevant tables before SQL,
    # so the value-dumping schema prompt stays within the model context. For this
    # corpus the 0.30 gate passes nearly every table, so this is the real bound.
    relevant = await asyncio.to_thread(select_relevant_tables, question, relevant)

    # Resolve domain hints (value glossaries, column/table notes) and pass them to
    # the SQL generator — parity with retrieve_analytical. Without this the SWEEP
    # SQL path saw bare locality codes and e.g. couldn't map "florida" -> MFL/PB.
    try:
        from src.api.routes_ingest import get_hint_store, get_metadata_store
        hints = await resolve_hints_for_schemas(relevant, get_hint_store(), get_metadata_store())
    except Exception:
        hints = None
    trace = await asyncio.to_thread(run_structured_lookup, question, relevant, "sweep", gate, None, hints)

    chunks: list = []
    try:
        qv = await asyncio.to_thread(embed_query, question)
        chunks = vector_store.search(
            vector=qv, user_groups=user_groups, top_k=20, tier="table_row", doc_ids=state.get("allowed_doc_ids"),
        )
    except Exception:
        chunks = []

    _boosts = {}
    try:
        _boosts = await get_feedback_boosts(qv, user_groups)
        chunks = apply_feedback_boosts_to_chunks(chunks, _boosts)
    except Exception:
        pass

    return {"sql_results": trace.rows, "retrieved_chunks": chunks,
            "structured_trace": trace.to_dict(), "feedback_boosts": _boosts,
            "warnings": [LOOKUP_FAILED] if trace.status == "error" else [
                note for note in [stopped_early(trace.sql, trace.rows, question)] if note]}
