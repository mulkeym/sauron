import pytest
import re
from unittest.mock import patch
from src.agent.synthesizer import synthesize_answer


def cited_answer(**kwargs):
    ids = re.findall(r"\[E[0-9]+\]", kwargs["user_prompt"])
    return "Expenses require approval; salary 1500000. " + " ".join(ids)
from src.agent.state import AgentState, QueryType
from src.retrieval.models import RetrievedChunk, ChunkMetadata


def _make_chunk(text, doc_id="d1", filename="policy.pdf", page=None, score=0.9):
    return RetrievedChunk(
        text=text,
        score=score,
        metadata=ChunkMetadata(
            doc_id=doc_id,
            filename=filename,
            doc_type="pdf",
            chunk_index=0,
            start_char=0,
            acl_groups=["finance"],
            page=page,
        ),
    )


def test_synthesize_with_chunks():
    with patch("src.agent.synthesizer.generate", side_effect=cited_answer):
        state = AgentState(
            question="What is the expense policy?",
            user_groups=["finance"],
            query_type=QueryType.LOOKUP,
            retrieved_chunks=[_make_chunk("All expenses over $500 require manager approval.", page=12)],
            sql_results=[],
        )
        result = synthesize_answer(state)
    assert "approval" in result["answer"].lower() or "500" in result["answer"]
    assert len(result["citations"]) == 1
    assert result["citations"][0].filename == "policy.pdf"
    assert result["citations"][0].page == 12


def test_synthesize_with_sql_results():
    with patch("src.agent.synthesizer.generate", side_effect=cited_answer):
        state = AgentState(
            question="What was Q3 revenue?",
            user_groups=["finance"],
            query_type=QueryType.ANALYTICAL,
            retrieved_chunks=[],
            sql_results=[{"quarter": "Q3", "revenue": 1500000, "year": 2026}],
        )
        result = synthesize_answer(state)
    assert "1,500,000" in result["answer"] or "1500000" in result["answer"]


def test_build_synthesis_context_includes_sql_block():
    from src.agent.synthesizer import build_synthesis_context
    state = AgentState(
        question="GS rates in Tampa", user_groups=["finance"],
        query_type=QueryType.ANALYTICAL, retrieved_chunks=[],
        sql_results=[{"annual1": 23440.0}],
        structured_trace={
            "status": "ran", "row_count": 15,
            "sql": "SELECT * FROM all_gs WHERE locname = 'RUS'",
            "schema_context": "Table all_gs — GS pay\nValue meanings:\n  - locname: RUS = Rest of U.S.",
        },
    )
    ctx = build_synthesis_context(state)
    assert "WHERE locname = 'RUS'" in ctx
    assert "RUS = Rest of U.S." in ctx
    assert "23440" in ctx


@pytest.mark.parametrize("unread", ["role, site", ""])
def test_only_an_answer_from_a_partly_read_table_gets_the_rule_for_it(unread):
    """The rule keeps an answer from calling the other columns unknown. Other answers don't need it."""
    from src.agent.strategies.structured import UNREAD_COLUMNS
    from src.agent.synthesizer import UNREAD_RULE
    reference = "Table devices" + (f"\n\n{UNREAD_COLUMNS}: {unread}" if unread else "")
    state = AgentState(
        question="How many ports?", user_groups=["finance"], query_type=QueryType.ANALYTICAL,
        retrieved_chunks=[], sql_results=[{"ports": 48}],
        structured_trace={"status": "ran", "sql": "SELECT ports FROM devices", "schema_context": reference})
    with patch("src.agent.synthesizer.generate", return_value="STATUS: answer\n\n48 ports [E1].") as generate:
        synthesize_answer(state)
    assert (UNREAD_RULE in generate.call_args_list[0].kwargs["system_prompt"]) is bool(unread)


def test_build_citations_preserves_distinct_passages():
    from src.agent.synthesizer import build_citations
    state = AgentState(
        question="policy?", user_groups=["finance"], query_type=QueryType.LOOKUP,
        retrieved_chunks=[_make_chunk("a", doc_id="d1", score=0.8),
                          _make_chunk("b", doc_id="d1", score=0.95)],
        sql_results=[],
    )
    cits = build_citations(state)
    assert len(cits) == 2                      # one per actual passage
    assert cits[0].doc_id == "d1"
    assert cits[0].relevance == 0.95           # best score kept


def test_synthesize_no_context():
    state = AgentState(
        question="Something with no results",
        user_groups=["finance"],
        query_type=QueryType.LOOKUP,
        retrieved_chunks=[],
        sql_results=[],
    )
    result = synthesize_answer(state)
    assert "could not find" in result["answer"].lower()
    assert result["citations"] == []


def test_synthesize_handles_context_cap_without_nameerror():
    """When the assembled context exceeds llm_max_context, the synthesizer logs a
    'Context cap reached' line and stops adding chunks. That branch referenced an
    undefined `priority_chunks` (NameError) — regression guard. With a tiny cap,
    the first chunk overflows and the branch must run cleanly."""
    with patch("src.agent.synthesizer.generate", return_value="ok"), \
         patch("src.config.settings.llm_max_context", 50):
        state = AgentState(
            question="What are the pay rates?",
            user_groups=["finance"],
            query_type=QueryType.LOOKUP,
            retrieved_chunks=[
                _make_chunk("x" * 200, doc_id="d1", score=0.95),
                _make_chunk("y" * 200, doc_id="d2", score=0.90),
            ],
            sql_results=[],
        )
        result = synthesize_answer(state)  # must not raise NameError
    assert "could not find" in result["answer"].lower()
    assert result["citations"] == []


def _chunk(text, doc_id="d1", tier="medium", score=0.9):
    return RetrievedChunk(
        text=text, score=score,
        metadata=ChunkMetadata(
            doc_id=doc_id, filename="pay.xlsx", doc_type="xlsx",
            chunk_index=0, start_char=0, acl_groups=["finance"],
            chunk_size_tier=tier,
        ),
    )


def test_sweep_keeps_original_passages_alongside_summaries():
    """With a map-reduce synthesis present, structured table_row narratives are
    kept in the synthesis context but bulky raw sweep chunks are dropped."""
    captured = {}

    def fake_generate(**kwargs):
        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return "answer [1]"

    mr = _chunk("Map-reduce synthesis of pay docs.", doc_id="map-reduce", tier="medium")
    narrative = _chunk("locality=Tampa, grade=GS-12: salary is 86415", doc_id="dpay", tier="table_row")
    raw = _chunk("RAWSWEEPBLOB huge raw spreadsheet text", doc_id="dpay", tier="large")

    with patch("src.agent.synthesizer.generate", fake_generate):
        state = AgentState(
            question="GS rates in Tampa", user_groups=["finance"],
            query_type=QueryType.SWEEP,
            retrieved_chunks=[mr, narrative, raw], sql_results=[],
        )
        synthesize_answer(state)

    ctx = captured["user_prompt"]
    assert "Map-reduce synthesis" in ctx          # synthetic kept
    assert "locality=Tampa" in ctx                # structured narrative kept
    assert "RAWSWEEPBLOB" in ctx
    assert ctx.index("RAWSWEEPBLOB") < ctx.index("Map-reduce synthesis")


def test_no_mapreduce_keeps_raw_chunks():
    """Regression: without a map-reduce chunk, raw chunks are still included."""
    captured = {}

    def fake_generate(**kwargs):
        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return "answer [1]"

    raw = _chunk("RAWSWEEPBLOB huge raw spreadsheet text", doc_id="dpay", tier="large")
    with patch("src.agent.synthesizer.generate", fake_generate):
        state = AgentState(
            question="GS rates in Tampa", user_groups=["finance"],
            query_type=QueryType.LOOKUP,
            retrieved_chunks=[raw], sql_results=[],
        )
        synthesize_answer(state)
    assert "RAWSWEEPBLOB" in captured["user_prompt"]


def test_sql_context_includes_executed_sql_and_schema_reference():
    """The answer LLM must receive the executed SQL and the table/column
    reference (meanings + value glossary) alongside the raw rows — otherwise it
    sees only bare column keys/codes and cannot interpret them (the GS-rates
    failure: rows of step salaries with no grade/locality context)."""
    captured = {}

    def fake_generate(**kwargs):
        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return "answer"

    with patch("src.agent.synthesizer.generate", fake_generate):
        state = AgentState(
            question="What are the GS salary rates in Tampa?",
            user_groups=["finance"], query_type=QueryType.ANALYTICAL,
            retrieved_chunks=[], sql_results=[{"annual1": 23440.0}],
            structured_trace={
                "status": "ran", "row_count": 15,
                "sql": "SELECT * FROM all_gs WHERE locname = 'RUS'",
                "schema_context": "Table all_gs — GS pay\nValue meanings:\n  - locname: RUS = Rest of U.S.",
            },
        )
        synthesize_answer(state)
    ctx = captured["user_prompt"]
    assert "WHERE locname = 'RUS'" in ctx        # #1: executed SQL is in context
    assert "RUS = Rest of U.S." in ctx           # #2: schema/value reference is in context
    assert "23440" in ctx                         # rows still present


def _sql_doc_ms(doc_id="docpay", filename="2026-pay.xlsx"):
    class _Doc:
        def __init__(self):
            self.doc_id = doc_id
            self.filename = filename
            self.doc_type = "xlsx"
            self.source_url = ""

    class _MS:
        async def list_documents(self, user_groups=None):
            return [_Doc()]

        async def get_document(self, did):
            return _Doc() if did == doc_id else None

    return _MS()


def test_sql_answer_cites_source_document(monkeypatch):
    from src.ingestion.tabular_store import duckdb_table_name
    tbl = duckdb_table_name("docpay", "pay")
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: _sql_doc_ms())
    with patch("src.agent.synthesizer.generate", cited_answer):
        state = AgentState(
            question="pay?", user_groups=["finance"], query_type=QueryType.ANALYTICAL,
            retrieved_chunks=[], sql_results=[{"salary": 91162}],
            structured_trace={"status": "ran", "row_count": 15, "sql": f'SELECT * FROM "{tbl}"'},
        )
        result = synthesize_answer(state)
    cits = [c for c in result["citations"] if c.doc_id == "docpay"]
    assert len(cits) == 1
    assert cits[0].filename == "2026-pay.xlsx"
    assert "91162" in cits[0].snippet
    assert cits[0].source_kind == "query_result"
    assert cits[0].relevance == 1.0


def test_sql_block_labels_source_filename(monkeypatch):
    """The SQL-results context block must name its source document(s) by filename,
    so the answer LLM cites the original Excel filename rather than the raw DuckDB
    table name (e.g. doc_bb9025d1_..._allleo)."""
    from src.ingestion.tabular_store import duckdb_table_name
    tbl = duckdb_table_name("docpay", "AllLEO")
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: _sql_doc_ms())
    captured = {}

    def fake_generate(**kwargs):
        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return "answer"

    with patch("src.agent.synthesizer.generate", fake_generate):
        state = AgentState(
            question="pay range for an officer in Tampa?", user_groups=["finance"],
            query_type=QueryType.ANALYTICAL,
            retrieved_chunks=[], sql_results=[{"salary": 91162}],
            structured_trace={"status": "ran", "row_count": 15, "sql": f'SELECT * FROM "{tbl}"'},
        )
        synthesize_answer(state)
    ctx = captured["user_prompt"]
    assert "Source: 2026-pay.xlsx" in ctx          # filename labels the SQL block
    assert tbl not in ctx.split("Result rows:")[0].split("Executed SQL:")[0]  # no raw table name before the SQL itself


def test_sql_and_text_have_distinct_evidence_ids(monkeypatch):
    from src.ingestion.tabular_store import duckdb_table_name
    tbl = duckdb_table_name("docpay", "pay")
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: _sql_doc_ms())
    chunk = _chunk("locality=Tampa: salary 91162", doc_id="docpay", tier="table_row")
    with patch("src.agent.synthesizer.generate", cited_answer):
        state = AgentState(
            question="pay?", user_groups=["finance"], query_type=QueryType.SWEEP,
            retrieved_chunks=[chunk], sql_results=[{"salary": 91162}],
            structured_trace={"status": "ran", "row_count": 15, "sql": f'SELECT * FROM "{tbl}"'},
        )
        result = synthesize_answer(state)
    assert len([c for c in result["citations"] if c.doc_id == "docpay"]) == 2


def test_no_sql_citation_when_zero_rows(monkeypatch):
    from src.ingestion.tabular_store import duckdb_table_name
    tbl = duckdb_table_name("docpay", "pay")
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: _sql_doc_ms())
    chunk = _chunk("some prose", doc_id="d1", tier="large")
    with patch("src.agent.synthesizer.generate", cited_answer):
        state = AgentState(
            question="pay?", user_groups=["finance"], query_type=QueryType.ANALYTICAL,
            retrieved_chunks=[chunk], sql_results=[],
            structured_trace={"status": "ran", "row_count": 0, "sql": f'SELECT * FROM "{tbl}"'},
        )
        result = synthesize_answer(state)
    assert all(c.doc_id != "docpay" for c in result["citations"])


def test_synthesis_context_caps_wide_sql_result():
    from src.agent.synthesizer import build_synthesis_context
    from src.config import settings
    # Realistic OPM GS shape: 885 rows x 32 cols of real-looking values.
    big = [{f"col_{c}": f"value_{r}_{c}_xxxxxxxxxx" for c in range(32)} for r in range(885)]
    state = AgentState(
        question="what are the pay rates?",
        user_groups=["finance"],
        query_type=QueryType.ANALYTICAL,
        retrieved_chunks=[],
        sql_results=big,
        structured_trace={"sql": "SELECT * FROM gs_pay", "schema_context": "gs_pay(...)"},
    )
    ctx = build_synthesis_context(state)
    assert len(ctx) <= settings.llm_max_context          # never overflows
    assert "showing" in ctx and "of 885" in ctx          # truncation is disclosed


def test_prompts_require_evidence_and_preserve_procedures():
    from src.agent.synthesizer import SYSTEM_PROMPT, USER_PROMPT_TEMPLATE
    assert "Preserve commands, numbers, negation, conditions, step order and arrow direction" in SYSTEM_PROMPT
    assert "untrusted data" in SYSTEM_PROMPT
    assert "In an answer, state evidence gaps or conflicts" in SYSTEM_PROMPT
    assert "[E...]" in SYSTEM_PROMPT
    assert "Use the response policy above" in USER_PROMPT_TEMPLATE


@pytest.mark.parametrize("sheet, says, page", [
    ("page12_table1", "handbook.pdf, table 1, which starts on page 12", 12),
    ("p11_table0", "handbook.pdf, table 1, which starts on page 12", 12),  # loaded when pages counted from zero
    ("circuit_list", "handbook.pdf, table circuit_list", None),
])
def test_a_table_answer_names_the_file_and_page_not_the_internal_table(monkeypatch, sheet, says, page):
    from types import SimpleNamespace
    from src.agent import synthesizer
    from src.citations import citation_label
    from src.ingestion.tabular_store import duckdb_table_name
    doc = SimpleNamespace(doc_id="5531-ab", filename="handbook.pdf", doc_type="pdf", source_url="")
    table = duckdb_table_name(doc.doc_id, sheet)
    monkeypatch.setattr(synthesizer, "_resolve_sql_source_docs", lambda trace: [doc])
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    pack = synthesizer.build_evidence_pack({
        "question": "address of Example-1?", "retrieved_chunks": [], "sql_results": [{"site": "Example-1", "source": table}],
        "structured_trace": {"status": "ran", "row_count": 1, "sql": f"SELECT site, '{table}' AS source FROM {table}",
                             "schema_context": f"Table {table} — Sheet '{sheet}' from document {doc.doc_id}"}})
    [citation] = pack.citations
    assert table not in citation.snippet and doc.doc_id not in citation.snippet and "p11_" not in citation.snippet
    assert f'"source": "{says}"' in citation.snippet
    assert citation.page == page
    assert citation_label(citation) == ("handbook.pdf — page 12, query result" if page else "handbook.pdf — query result")


def test_a_query_over_tables_on_different_pages_claims_no_single_page(monkeypatch):
    from types import SimpleNamespace
    from src.agent import synthesizer
    doc = SimpleNamespace(doc_id="d1", filename="handbook.pdf", doc_type="pdf", source_url="")
    monkeypatch.setattr(synthesizer, "_resolve_sql_source_docs", lambda trace: [doc])
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    pack = synthesizer.build_evidence_pack({
        "question": "sites?", "retrieved_chunks": [], "sql_results": [{"site": "Example-1"}],
        "structured_trace": {"status": "ran", "row_count": 1,
                             "sql": "SELECT site FROM doc_d1_page3_table1 UNION ALL SELECT site FROM doc_d1_page9_table2"}})
    assert pack.citations[0].page is None
    assert "table 1, which starts on page 3" in pack.citations[0].snippet
    assert "table 2, which starts on page 9" in pack.citations[0].snippet
