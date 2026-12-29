import json
import duckdb
import pytest
from src.agent.strategies import structured as S
from src.db.schema_registry import TableSchema, ColumnSchema


def test_classify_empty():
    assert S._classify_sql_result([]) == "empty"


def test_classify_degenerate_all_null():
    rows = [{"a": None, "b": None}, {"a": None, "b": None}]
    assert S._classify_sql_result(rows) == "degenerate"


def test_classify_satisfactory():
    rows = [{"locality": "Tampa", "salary": 86415}]
    assert S._classify_sql_result(rows) == "satisfactory"


def test_classify_too_large(monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "sql_result_budget_chars", 50)
    monkeypatch.setattr(settings, "llm_max_context", 200000)
    rows = [{"locality": f"loc{i}", "salary": i} for i in range(100)]
    assert S._classify_sql_result(rows) == "too_large"


def test_feedback_too_large_mentions_aggregate():
    rows = [{"a": i} for i in range(885)]
    fb = S._repair_feedback("too_large", rows=rows, sql="SELECT * FROM t", question="q")
    assert "885" in fb
    assert "aggregate" in fb.lower()
    assert "SELECT * FROM t" in fb


def test_feedback_empty_mentions_filter():
    fb = S._repair_feedback("empty", rows=[], sql="SELECT * FROM t WHERE x='z'", question="q")
    assert "no rows" in fb.lower()
    assert "filter" in fb.lower()


def test_feedback_error_includes_error():
    fb = S._repair_feedback("error", rows=[], sql="SELEKT", question="q", error="syntax error")
    assert "syntax error" in fb


def test_feedback_includes_judge_reason():
    rows = [{"a": i} for i in range(885)]
    fb = S._repair_feedback("too_large", rows=rows, sql="SELECT * FROM t",
                            question="q", judge_reason="wrong column")
    assert "wrong column" in fb


def _schema(table, ncols):
    return TableSchema(database="tab", table=table,
                       columns=[ColumnSchema(name=f"c{i}", dtype="DOUBLE") for i in range(ncols)])


def test_wide_table_gate_fires_for_big_table(monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "sql_wide_table_cell_threshold", 100)
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE big AS SELECT range AS c0, range AS c1 FROM range(60)")  # 60 rows
    schema = _schema("big", 2)  # 60*2 = 120 > 100
    block = S._wide_table_steering(con, [schema])
    assert "big" in block
    assert "aggregat" in block.lower()


def test_wide_table_gate_silent_for_small_table(monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "sql_wide_table_cell_threshold", 100000)
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE small AS SELECT range AS c0 FROM range(3)")
    assert S._wide_table_steering(con, [_schema("small", 1)]) == ""


def test_prompt_no_longer_prefers_select_star():
    assert "prefer `SELECT *`" not in S.TEXT_TO_SQL_PROMPT
    assert "narrowest set of columns" in S.TEXT_TO_SQL_PROMPT


def test_relevance_judge_parses_unhelpful():
    def fake_gen(system_prompt, user_prompt, **kw):
        return '{"helpful": false, "reason": "rows are about grades not localities"}'
    helpful, reason = S._relevance_judge(fake_gen, "what are pay rates by locality?",
                                         [{"grade": "GS-12"}])
    assert helpful is False
    assert "localities" in reason


def test_relevance_judge_defaults_helpful_on_bad_json():
    def fake_gen(system_prompt, user_prompt, **kw):
        return "not json at all"
    helpful, reason = S._relevance_judge(fake_gen, "q", [{"a": 1}])
    assert helpful is True
    assert reason == ""


def test_generate_sql_passes_extra_context_and_temp():
    seen = {}
    def fake_gen(system_prompt, user_prompt, temperature=0.1, max_tokens=2048):
        seen["user"] = user_prompt
        seen["temp"] = temperature
        return "SELECT 1"
    sql = S.generate_sql("SCHEMA", "my question", generate_fn=fake_gen,
                         extra_user_context="\nNOTE: aggregate please", temperature=0.3)
    assert sql == "SELECT 1"
    assert "my question" in seen["user"]
    assert "aggregate please" in seen["user"]
    assert seen["temp"] == 0.3


def _make_con_with_pay():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE pay AS SELECT * FROM (VALUES "
                "('Tampa','GS-12',86415),('Boston','GS-12',92000),('Denver','GS-13',99000)) "
                "AS t(locality, grade, salary)")
    return con


def test_fit_clean_result_one_generation():
    calls = []
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        calls.append(user_prompt)
        return "SELECT * FROM pay"
    con = _make_con_with_pay()
    res = S._generate_run_fit(con, "what are the pay rates?", [_schema("pay", 3)],
                              generate_fn=fake_gen)
    assert res.verdict == "satisfactory"
    assert res.attempts == 1
    assert len(res.rows) == 3
    assert len(calls) == 1  # no retry, no judge


def test_fit_retries_when_first_is_empty(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    seq = iter(["SELECT * FROM pay WHERE locality='nowhere'",  # empty
                "SELECT * FROM pay"])                          # good
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        return next(seq)
    con = _make_con_with_pay()
    res = S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert res.verdict == "satisfactory"
    assert res.attempts == 2
    assert len(res.rows) == 3


def test_fit_exhausts_and_returns_best_valid(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    monkeypatch.setattr("src.config.settings.sql_result_budget_chars", 10)  # force too_large
    monkeypatch.setattr("src.config.settings.sql_repair_max_retries", 2)
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        return "SELECT * FROM pay"  # always too_large under budget=10
    con = _make_con_with_pay()
    res = S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert res.verdict == "too_large"
    assert res.attempts == 3  # orig + 2 retries
    assert len(res.rows) == 3  # best valid result kept, not discarded


def test_fit_raises_when_all_attempts_error(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        return "SELEKT bad sql"  # raises in run_sql
    con = _make_con_with_pay()
    import pytest
    with pytest.raises(Exception):
        S._generate_run_fit(con, "q", [_schema("pay", 3)], generate_fn=fake_gen)


def test_run_structured_lookup_uses_loop(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    # connect_tabular returns our in-memory con with a pay table
    con = _make_con_with_pay()
    monkeypatch.setattr("src.ingestion.tabular_store.connect_tabular",
                        lambda read_only=False: con)
    seq = iter(["SELECT * FROM pay WHERE locality='nope'", "SELECT * FROM pay"])
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        return next(seq)
    trace = S.run_structured_lookup("pay rates?", [_schema("pay", 3)], "analytical",
                                    generate_fn=fake_gen)
    assert trace.status == "ran"
    assert trace.row_count == 3      # recovered after the empty first attempt


def test_structured_sql_rows_uses_loop(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    con = _make_con_with_pay()
    monkeypatch.setattr("src.ingestion.tabular_store.connect_tabular",
                        lambda read_only=False: con)
    seq = iter(["SELECT * FROM pay WHERE grade='none'", "SELECT * FROM pay"])
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        return next(seq)
    rows = S.structured_sql_rows("pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert len(rows) == 3  # recovered after empty first attempt


def test_loop_passes_judge_reason_into_retry(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", True)
    monkeypatch.setattr("src.config.settings.sql_result_budget_chars", 10)  # force too_large
    monkeypatch.setattr("src.config.settings.sql_repair_max_retries", 1)
    sql_prompts = []
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        if system_prompt == S._JUDGE_PROMPT:
            return '{"helpful": false, "reason": "wrong entity"}'
        sql_prompts.append(user_prompt)
        return "SELECT * FROM pay"
    con = _make_con_with_pay()
    S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    # the second SQL-generation prompt must carry the judge's reason as feedback
    assert any("wrong entity" in p for p in sql_prompts[1:])


def test_generate_sql_forwards_thinking_when_true():
    seen = {}
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048, **kwargs):
        seen.update(kwargs)
        return "SELECT 1"
    assert S.generate_sql("SCHEMA", "q", generate_fn=fake_gen, thinking=True) == "SELECT 1"
    assert seen.get("thinking") is True


def test_generate_sql_omits_thinking_when_false():
    # Stub WITHOUT **kwargs: if generate_sql passed thinking when False, this raises.
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048):
        return "SELECT 1"
    assert S.generate_sql("SCHEMA", "q", generate_fn=fake_gen) == "SELECT 1"


def test_fit_enables_thinking_on_wide_table(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    monkeypatch.setattr("src.config.settings.sql_wide_table_cell_threshold", 1)  # pay (9 cells) counts as wide
    monkeypatch.setattr("src.config.settings.sql_thinking_on_wide_table", True)
    seen = {}
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048, **kwargs):
        seen["thinking"] = kwargs.get("thinking", False)
        return "SELECT * FROM pay"
    con = _make_con_with_pay()
    S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert seen["thinking"] is True


def test_fit_no_thinking_on_small_table(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    monkeypatch.setattr("src.config.settings.sql_wide_table_cell_threshold", 100000)  # not wide
    monkeypatch.setattr("src.config.settings.sql_thinking_on_wide_table", True)
    seen = {}
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048, **kwargs):
        seen["thinking"] = kwargs.get("thinking", False)
        return "SELECT * FROM pay"
    con = _make_con_with_pay()
    S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert seen["thinking"] is False


def test_fit_thinking_disabled_by_config(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", False)
    monkeypatch.setattr("src.config.settings.sql_wide_table_cell_threshold", 1)  # wide
    monkeypatch.setattr("src.config.settings.sql_thinking_on_wide_table", False)  # but master switch off
    seen = {}
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048, **kwargs):
        seen["thinking"] = kwargs.get("thinking", False)
        return "SELECT * FROM pay"
    con = _make_con_with_pay()
    S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert seen["thinking"] is False


def test_fit_judge_call_never_thinks(monkeypatch):
    monkeypatch.setattr("src.config.settings.sql_relevance_judge_enabled", True)
    monkeypatch.setattr("src.config.settings.sql_wide_table_cell_threshold", 1)   # wide -> sql gen thinks
    monkeypatch.setattr("src.config.settings.sql_thinking_on_wide_table", True)
    monkeypatch.setattr("src.config.settings.sql_result_budget_chars", 10)        # force too_large -> judge runs
    monkeypatch.setattr("src.config.settings.sql_repair_max_retries", 1)
    judge_thinking = []
    def fake_gen(system_prompt, user_prompt, temperature=0.0, max_tokens=2048, **kwargs):
        if system_prompt == S._JUDGE_PROMPT:
            judge_thinking.append(kwargs.get("thinking", False))
            return '{"helpful": true}'
        return "SELECT * FROM pay"
    con = _make_con_with_pay()
    S._generate_run_fit(con, "pay rates?", [_schema("pay", 3)], generate_fn=fake_gen)
    assert judge_thinking and all(t is False for t in judge_thinking)


def test_wide_table_steering_leads_with_aggregation_example(monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "sql_wide_table_cell_threshold", 100)
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE big AS SELECT range AS c0, range AS c1 FROM range(60)")
    block = S._wide_table_steering(con, [_schema("big", 2)])
    assert "GROUP BY" in block            # worked aggregation example present
    assert "aggregation" in block.lower()
    assert "LIMIT" not in block            # no longer offered as an equal option


# --- values the model typed into the query ---------------------------------------

def _sites():
    con = duckdb.connect(":memory:")
    for table, first in (("plan_a", 1), ("plan_b", 5)):
        con.execute(f"CREATE TABLE {table} (site VARCHAR, address VARCHAR, speed INTEGER)")
        con.executemany(f"INSERT INTO {table} VALUES (?, ?, ?)", [(f"Example-{n}", f"192.0.2.{n}", n * 100) for n in range(first, first + 3)])
    return con, [TableSchema(database="tab", table=t, columns=[
        ColumnSchema(name="site", dtype="VARCHAR"), ColumnSchema(name="address", dtype="VARCHAR"),
        ColumnSchema(name="speed", dtype="INTEGER")]) for t in ("plan_a", "plan_b")]


@pytest.mark.parametrize("sql, typed", [
    ("SELECT site, 'loopback' AS backup_link, 12 AS page FROM plan_a", {"backup_link", "page"}),
    ("SELECT site, address FROM plan_a UNION ALL SELECT site, 'fibre' AS uplink FROM plan_b", {"uplink"}),
    ("WITH x AS (SELECT site, CAST('4' AS INTEGER) AS page FROM plan_a) SELECT * FROM x", {"page"}),
    ("SELECT * FROM (SELECT site, 'a' || 'b' AS kind FROM plan_a) s", {"kind"}),
    # Read or worked out from the data, or true because the query says so.
    ("SELECT site, address FROM plan_a", set()),
    ("SELECT COUNT(*) AS sites, ROUND(AVG(speed), 1) AS mean, MAX(speed) - 1 AS below FROM plan_a", set()),
    ("SELECT site, CASE WHEN speed > 200 THEN 'fast' ELSE 'slow' END AS pace FROM plan_a", set()),
    ("SELECT 'Example-1' AS site, address FROM plan_a WHERE site = 'Example-1'", set()),
    ("SELECT 'plan_a' AS source, site FROM plan_a UNION ALL SELECT 'plan_b', site FROM plan_b", set()),
    ("SELECT site, NULL AS uplink FROM plan_a WHERE EXISTS (SELECT 1 FROM plan_b) ORDER BY 1 LIMIT 5", set()),
    ("not a query", set()),
])
def test_values_typed_into_a_query_are_recognised(sql, typed):
    from src.ingestion.tabular_store import typed_in_values
    con, _ = _sites()
    assert set(typed_in_values(con, sql)) == typed


def _model(*replies):
    asked = []

    def reply(system_prompt, user_prompt, **k):
        asked.append(user_prompt)
        return replies[min(len(asked), len(replies)) - 1]
    return reply, asked


def test_a_query_with_a_typed_in_value_is_asked_for_again():
    con, schemas = _sites()
    model, asked = _model("SELECT site, 'loopback' AS backup_link FROM plan_a", "SELECT site, address FROM plan_a")
    fit = S._generate_run_fit(con, "addresses?", schemas, generate_fn=model)
    assert fit.rows[0] == {"site": "Example-1", "address": "192.0.2.1"}
    assert "backup_link" in asked[1] and "NO_TABLE" in asked[1]


def test_invented_results_are_never_returned():
    con, schemas = _sites()
    model, _ = _model("SELECT site, 'loopback' AS backup_link FROM plan_a")
    with pytest.raises(S.NoAnswerableSql):
        S._generate_run_fit(con, "backup link of every site?", schemas, generate_fn=model)


@pytest.mark.parametrize("reply", ["NO_TABLE", "```sql\nNO_TABLE\n```", "NO_TABLE."])
def test_the_model_can_say_that_no_table_holds_the_answer(reply):
    con, schemas = _sites()
    model, asked = _model(reply)
    with pytest.raises(S.NoAnswerableSql):
        S._generate_run_fit(con, "backup link of every site?", schemas, generate_fn=model)
    assert len(asked) == 1  # its answer is accepted, not argued with
