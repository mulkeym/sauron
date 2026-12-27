"""Tests for the table-aware query classifier."""
import pytest
from unittest.mock import patch
from src.generation.llm_client import LLMOutputLimitError
from src.agent.state import QueryType, AgentState
from src.agent import classifier
from src.agent.classifier import format_available_tables, classify_query
from src.db.schema_registry import TableSchema, ColumnSchema
from src.agent.classifier import _classify_node_factory
from src.db.schema_registry import SchemaRegistry
from src.agent.classifier import _hint_note
from src.agent.strategies.hint_resolver import ResolvedHints


def test_hint_note_combines_table_notes_and_glossary_meanings():
    rh = ResolvedHints(
        column_glossaries={"col_0": {"O-1": "Commissioned Officer", "E-1": "Enlisted Member"}},
        column_notes={},
        table_notes=["U.S. military active-duty basic pay"],
    )
    note = _hint_note(rh)
    assert "U.S. military active-duty basic pay" in note
    assert "Commissioned Officer" in note
    assert "Enlisted Member" in note


def test_hint_note_is_length_capped():
    rh = ResolvedHints(table_notes=["x" * 500])
    assert len(_hint_note(rh)) <= 200


def test_format_available_tables_appends_note_when_hint_present():
    s = _schema(table="doc_pay", desc="financial values indexed by col_0")
    hints = {"doc_pay": ResolvedHints(table_notes=["U.S. military active-duty basic pay"])}
    line = format_available_tables([s], hints)
    assert line.startswith("- doc_pay: financial values indexed by col_0")
    assert "U.S. military active-duty basic pay" in line


def test_format_available_tables_unchanged_without_hints():
    # Byte-identical to pre-change behavior when no hints are supplied.
    assert format_available_tables([_schema()]) == "- doc_x_pay: GS pay by grade and step"
    assert format_available_tables([_schema()], {}) == "- doc_x_pay: GS pay by grade and step"


def _schema(table="doc_x_pay", desc="GS pay by grade and step", acl=None):
    return TableSchema(database="spreadsheets", table=table,
                       columns=[ColumnSchema("grade", "VARCHAR", "")],
                       description=desc, acl_groups=acl or ["ALL"])


def test_format_available_tables():
    assert format_available_tables([_schema()]) == "- doc_x_pay: GS pay by grade and step"
    assert format_available_tables([]) == ""


def test_classify_injects_tables_and_can_pick_analytical(monkeypatch):
    captured = {}
    def fake_generate(system_prompt, user_prompt, **kwargs):
        captured["system"] = system_prompt
        return '{"query_type": "analytical", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)

    out = classify_query({"question": "pay for GS-12 step 5"},
                         available_tables="- doc_x_pay: GS pay by grade and step")
    assert "doc_x_pay" in captured["system"]            # tables injected into the prompt
    assert "Available structured tables" in captured["system"]
    assert out["query_type"] == QueryType.ANALYTICAL


def test_classify_omits_tables_section_when_none(monkeypatch):
    captured = {}
    def fake_generate(system_prompt, user_prompt, **kwargs):
        captured["system"] = system_prompt
        return '{"query_type": "lookup", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)

    classify_query({"question": "who is John?"})
    assert "Available structured tables" not in captured["system"]


@pytest.mark.asyncio
async def test_node_factory_passes_acl_filtered_tables(monkeypatch):
    captured = {}
    def fake_generate(system_prompt, user_prompt, **kwargs):
        captured["system"] = system_prompt
        return '{"query_type": "analytical", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _no_memory(q):
        return None
    monkeypatch.setattr(classifier, "get_best_strategy", _no_memory, raising=False)

    reg = SchemaRegistry()
    reg.register(_schema(table="doc_pay", desc="pay", acl=["ALL"]))
    reg.register(_schema(table="doc_secret", desc="secret", acl=["admins"]))

    node = _classify_node_factory(reg)
    out = await node({"question": "pay?", "user_groups": ["ALL"]})

    assert "doc_pay" in captured["system"]          # visible to ALL
    assert "doc_secret" not in captured["system"]   # ACL-filtered out
    assert out["query_type"] == QueryType.ANALYTICAL


@pytest.mark.asyncio
async def test_node_factory_with_no_registry(monkeypatch):
    captured = {}
    def fake_generate(system_prompt, user_prompt, **kwargs):
        captured["system"] = system_prompt
        return '{"query_type": "lookup", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _no_memory(q):
        return None
    monkeypatch.setattr(classifier, "get_best_strategy", _no_memory, raising=False)

    node = _classify_node_factory(None)
    await node({"question": "x", "user_groups": ["ALL"]})
    assert "Available structured tables" not in captured["system"]


def test_classify_lookup():
    with patch("src.agent.classifier.generate", return_value='{"query_type": "lookup", "sub_tasks": ["Find policy 4.2 content"]}'):
        state = AgentState(question="What does policy 4.2 say?", user_groups=["finance"])
        result = classify_query(state)
    assert result["query_type"] == QueryType.LOOKUP


def test_classify_sweep():
    with patch("src.agent.classifier.generate", return_value='{"query_type": "sweep", "sub_tasks": ["Find all questions by Mike in meetings"]}'):
        state = AgentState(question="What questions did Mike ask in all meetings the last 30 days?", user_groups=["engineering"])
        result = classify_query(state)
    assert result["query_type"] == QueryType.SWEEP


def test_classify_analytical():
    with patch("src.agent.classifier.generate", return_value='{"query_type": "analytical", "sub_tasks": ["Query Q3 revenue from database"]}'):
        state = AgentState(question="What was our Q3 revenue?", user_groups=["finance"])
        result = classify_query(state)
    assert result["query_type"] == QueryType.ANALYTICAL


def test_classify_cross_reference():
    with patch("src.agent.classifier.generate", return_value='{"query_type": "cross_reference", "sub_tasks": ["Get Q3 spending from database", "Find expense policy in docs"]}'):
        state = AgentState(question="Does our Q3 spending comply with policy 4.2?", user_groups=["finance"])
        result = classify_query(state)
    assert result["query_type"] == QueryType.CROSS_REFERENCE
    assert len(result["sub_tasks"]) == 2


def test_classify_temporal():
    with patch("src.agent.classifier.generate", return_value='{"query_type": "temporal", "sub_tasks": ["Find docs changed in last month"]}'):
        state = AgentState(question="What policies changed last month?", user_groups=["finance"])
        result = classify_query(state)
    assert result["query_type"] == QueryType.TEMPORAL


def test_classify_fallback_on_bad_json():
    with patch("src.agent.classifier.generate", return_value="I'm not sure how to classify this"):
        state = AgentState(question="Tell me something", user_groups=["finance"])
        result = classify_query(state)
    assert result["query_type"] == QueryType.LOOKUP


def test_format_available_tables_is_order_stable():
    from types import SimpleNamespace
    a = SimpleNamespace(table="doc_a_pay", description="A pay")
    b = SimpleNamespace(table="doc_b_pay", description="B pay")
    c = SimpleNamespace(table="doc_c_pay", description="C pay")
    out1 = format_available_tables([c, a, b])
    out2 = format_available_tables([b, c, a])
    assert out1 == out2
    assert out1 == "- doc_a_pay: A pay\n- doc_b_pay: B pay\n- doc_c_pay: C pay"


@pytest.mark.asyncio
async def test_classify_node_soft_override_applies(monkeypatch):
    import src.agent.classifier as clf

    monkeypatch.setattr(clf, "classify_query",
                        lambda state, available_tables="": {"query_type": QueryType.LOOKUP, "sub_tasks": ["q"]})
    async def fake_best(q):
        return {"strategy": "sweep", "count": 5, "margin": 0.5, "avg_cited": 8.0}
    monkeypatch.setattr(clf, "get_best_strategy", fake_best, raising=False)
    monkeypatch.setattr(clf.settings, "strategy_memory_enabled", True)
    monkeypatch.setattr(clf.settings, "strategy_memory_min_runs", 3)
    monkeypatch.setattr(clf.settings, "strategy_memory_margin", 0.15)

    node = clf._classify_node_factory(schema_registry=None)
    out = await node({"question": "q", "user_groups": ["ALL"]})
    assert out["query_type"] == QueryType.SWEEP
    assert out["strategy_memory"]["overrode"] is True


@pytest.mark.asyncio
async def test_classify_node_respects_min_runs(monkeypatch):
    import src.agent.classifier as clf

    monkeypatch.setattr(clf, "classify_query",
                        lambda state, available_tables="": {"query_type": QueryType.LOOKUP, "sub_tasks": ["q"]})
    async def fake_best(q):
        return {"strategy": "sweep", "count": 2, "margin": 0.9, "avg_cited": 8.0}
    monkeypatch.setattr(clf, "get_best_strategy", fake_best, raising=False)
    monkeypatch.setattr(clf.settings, "strategy_memory_enabled", True)
    monkeypatch.setattr(clf.settings, "strategy_memory_min_runs", 3)
    monkeypatch.setattr(clf.settings, "strategy_memory_margin", 0.15)

    node = clf._classify_node_factory(schema_registry=None)
    out = await node({"question": "q", "user_groups": ["ALL"]})
    assert out["query_type"] == QueryType.LOOKUP
    assert out["strategy_memory"]["overrode"] is False


@pytest.mark.asyncio
async def test_classify_node_failopen(monkeypatch):
    import src.agent.classifier as clf
    monkeypatch.setattr(clf, "classify_query",
                        lambda state, available_tables="": {"query_type": QueryType.LOOKUP, "sub_tasks": ["q"]})
    async def boom(q):
        raise RuntimeError("db down")
    monkeypatch.setattr(clf, "get_best_strategy", boom, raising=False)
    monkeypatch.setattr(clf.settings, "strategy_memory_enabled", True)

    node = clf._classify_node_factory(schema_registry=None)
    out = await node({"question": "q", "user_groups": ["ALL"]})
    assert out["query_type"] == QueryType.LOOKUP
    assert "strategy_memory" in out
    assert out["strategy_memory"]["reason"] == "error"


def test_hint_note_dedupes_table_notes():
    rh = ResolvedHints(table_notes=["pay table", "pay table", "extra note"])
    note = _hint_note(rh)
    assert note.count("pay table") == 1
    assert "extra note" in note


@pytest.mark.asyncio
async def test_classify_node_respects_margin(monkeypatch):
    import src.agent.classifier as clf

    monkeypatch.setattr(clf, "classify_query",
                        lambda state, available_tables="": {"query_type": QueryType.LOOKUP, "sub_tasks": ["q"]})
    async def fake_best(q):
        return {"strategy": "sweep", "count": 10, "margin": 0.05, "avg_cited": 8.0}  # margin below 0.15
    monkeypatch.setattr(clf, "get_best_strategy", fake_best, raising=False)
    monkeypatch.setattr(clf.settings, "strategy_memory_enabled", True)
    monkeypatch.setattr(clf.settings, "strategy_memory_min_runs", 3)
    monkeypatch.setattr(clf.settings, "strategy_memory_margin", 0.15)

    node = clf._classify_node_factory(schema_registry=None)
    out = await node({"question": "q", "user_groups": ["ALL"]})
    assert out["query_type"] == QueryType.LOOKUP        # not overridden
    assert out["strategy_memory"]["overrode"] is False
    assert out["strategy_memory"]["reason"] == "below gate"


@pytest.mark.asyncio
async def test_node_factory_injects_resolved_hint_notes(monkeypatch):
    captured = {}
    def fake_generate(system_prompt, user_prompt, **kwargs):
        captured["system"] = system_prompt
        return '{"query_type": "analytical", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _no_memory(q):
        return None
    monkeypatch.setattr(classifier, "get_best_strategy", _no_memory, raising=False)

    from src.agent.strategies.hint_resolver import ResolvedHints
    async def _fake_hints(schemas):
        return {"doc_pay": ResolvedHints(table_notes=["U.S. military active-duty basic pay"])}
    monkeypatch.setattr(classifier, "_resolve_hints_for_classifier", _fake_hints)

    reg = SchemaRegistry()
    reg.register(_schema(table="doc_pay", desc="financial values indexed by col_0", acl=["ALL"]))

    node = _classify_node_factory(reg)
    out = await node({"question": "pay range for an officer?", "user_groups": ["ALL"]})

    assert "U.S. military active-duty basic pay" in captured["system"]
    assert out["query_type"] == QueryType.ANALYTICAL


@pytest.mark.asyncio
async def test_resolve_hints_for_classifier_fails_open(monkeypatch):
    # Any error resolving hints must yield {} (never break classification).
    import src.agent.strategies.structured as structured
    async def _boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(structured, "resolve_hints_for_schemas", _boom)
    assert await classifier._resolve_hints_for_classifier([_schema()]) == {}


@pytest.mark.asyncio
async def test_memory_does_not_override_analytical(monkeypatch):
    # LLM picks ANALYTICAL (capability-gated); memory wants lookup past the gates.
    # The override must be suppressed and recorded as "protected".
    monkeypatch.setattr(classifier.settings, "strategy_memory_enabled", True)
    def fake_generate(system_prompt, user_prompt, **kwargs):
        return '{"query_type": "analytical", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _best(q):
        return {"strategy": "lookup", "count": 3, "margin": 1.0}
    monkeypatch.setattr(classifier, "get_best_strategy", _best, raising=False)
    async def _no_hints(schemas):
        return {}
    monkeypatch.setattr(classifier, "_resolve_hints_for_classifier", _no_hints)

    reg = SchemaRegistry()
    reg.register(_schema(table="doc_pay", desc="military pay", acl=["ALL"]))
    node = _classify_node_factory(reg)
    out = await node({"question": "pay range for an officer?", "user_groups": ["ALL"]})

    assert out["query_type"] == QueryType.ANALYTICAL
    assert out["strategy_memory"]["overrode"] is False
    assert out["strategy_memory"]["reason"] == "protected"
    assert out["strategy_memory"]["memory_best"] == "lookup"


@pytest.mark.asyncio
async def test_memory_still_overrides_non_analytical(monkeypatch):
    # Regression: a learned override among non-structured strategies still applies.
    monkeypatch.setattr(classifier.settings, "strategy_memory_enabled", True)
    def fake_generate(system_prompt, user_prompt, **kwargs):
        return '{"query_type": "lookup", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _best(q):
        return {"strategy": "sweep", "count": 5, "margin": 0.5}
    monkeypatch.setattr(classifier, "get_best_strategy", _best, raising=False)

    node = _classify_node_factory(None)
    out = await node({"question": "list all contracts", "user_groups": ["ALL"]})

    assert out["query_type"] == QueryType.SWEEP
    assert out["strategy_memory"]["overrode"] is True
    assert out["strategy_memory"]["reason"] == "override"


@pytest.mark.asyncio
async def test_memory_agreement_on_analytical_unchanged(monkeypatch):
    # When memory agrees with an ANALYTICAL pick, reason stays "agreed".
    monkeypatch.setattr(classifier.settings, "strategy_memory_enabled", True)
    def fake_generate(system_prompt, user_prompt, **kwargs):
        return '{"query_type": "analytical", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _best(q):
        return {"strategy": "analytical", "count": 3, "margin": 1.0}
    monkeypatch.setattr(classifier, "get_best_strategy", _best, raising=False)

    node = _classify_node_factory(None)
    out = await node({"question": "pay range for an officer?", "user_groups": ["ALL"]})

    assert out["query_type"] == QueryType.ANALYTICAL
    assert out["strategy_memory"]["overrode"] is False
    assert out["strategy_memory"]["reason"] == "agreed"


@pytest.mark.asyncio
async def test_memory_below_gate_unchanged(monkeypatch):
    # A differing memory pick that fails the count gate is "below gate", no override.
    monkeypatch.setattr(classifier.settings, "strategy_memory_enabled", True)
    def fake_generate(system_prompt, user_prompt, **kwargs):
        return '{"query_type": "lookup", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _best(q):
        return {"strategy": "sweep", "count": 1, "margin": 1.0}
    monkeypatch.setattr(classifier, "get_best_strategy", _best, raising=False)

    node = _classify_node_factory(None)
    out = await node({"question": "who is John?", "user_groups": ["ALL"]})

    assert out["query_type"] == QueryType.LOOKUP
    assert out["strategy_memory"]["overrode"] is False
    assert out["strategy_memory"]["reason"] == "below gate"


def test_classify_metadata_routes_when_about_files():
    with patch("src.agent.classifier.generate",
               return_value='{"query_type": "metadata", "sub_tasks": []}'):
        result = classify_query({"question": "How many PDFs do we have?"})
    assert result["query_type"] == QueryType.METADATA


@pytest.mark.asyncio
async def test_memory_does_not_override_metadata(monkeypatch):
    # METADATA is a deterministic capability pick; a learned LOOKUP must not override it.
    monkeypatch.setattr(classifier.settings, "strategy_memory_enabled", True)
    def fake_generate(system_prompt, user_prompt, **kwargs):
        return '{"query_type": "metadata", "sub_tasks": []}'
    monkeypatch.setattr(classifier, "generate", fake_generate)
    async def _best(q):
        return {"strategy": "lookup", "count": 3, "margin": 1.0}
    monkeypatch.setattr(classifier, "get_best_strategy", _best, raising=False)

    node = _classify_node_factory(None)
    out = await node({"question": "how many files are there?", "user_groups": ["ALL"]})

    assert out["query_type"] == QueryType.METADATA
    assert out["strategy_memory"]["overrode"] is False
    assert out["strategy_memory"]["reason"] == "protected"


# --- reason + progress sub-steps (async-status visibility) ---

def test_classify_query_returns_reason(monkeypatch):
    monkeypatch.setattr(classifier, "generate",
                        lambda **kw: '{"query_type": "lookup", "sub_tasks": ["x"], "reason": "a single fact lookup"}')
    out = classify_query({"question": "what is the capital"})
    assert out["reason"] == "a single fact lookup"


def test_classify_query_reason_defaults_empty(monkeypatch):
    monkeypatch.setattr(classifier, "generate",
                        lambda **kw: '{"query_type": "lookup", "sub_tasks": ["x"]}')
    out = classify_query({"question": "x"})
    assert out["reason"] == ""


@pytest.mark.asyncio
async def test_classify_node_emits_progress_substeps(monkeypatch):
    import src.agent.classifier as clf
    monkeypatch.setattr(clf, "classify_query",
                        lambda state, available_tables="": {"query_type": QueryType.LOOKUP,
                                                            "sub_tasks": ["x"], "reason": "simple"})
    async def fake_best(q):
        return None
    monkeypatch.setattr(clf, "get_best_strategy", fake_best, raising=False)
    monkeypatch.setattr(clf.settings, "strategy_memory_enabled", True)

    node = clf._classify_node_factory(schema_registry=None)  # None -> no classify.hints stage
    calls = []
    out = await node({"question": "q", "user_groups": ["ALL"],
                      "progress": lambda name, detail=None: calls.append((name, detail))})

    names = [c[0] for c in calls]
    assert names == ["classify.llm", "classify.strategy", "classify.done"]
    detail = calls[-1][1]
    assert detail["kind"] == "classification"
    data = detail["data"]
    assert data["query_type"] == "lookup"
    assert data["reason"] == "simple"
    assert data["sub_tasks"] == ["x"]
    assert "strategy_memory" in data
    assert out["query_type"] == QueryType.LOOKUP


@pytest.mark.asyncio
async def test_classify_node_progress_optional(monkeypatch):
    import src.agent.classifier as clf
    monkeypatch.setattr(clf, "classify_query",
                        lambda state, available_tables="": {"query_type": QueryType.LOOKUP,
                                                            "sub_tasks": ["x"], "reason": ""})
    async def fake_best(q):
        return None
    monkeypatch.setattr(clf, "get_best_strategy", fake_best, raising=False)
    node = clf._classify_node_factory(schema_registry=None)
    out = await node({"question": "q", "user_groups": ["ALL"]})  # no 'progress' -> must not error
    assert out["query_type"] == QueryType.LOOKUP


def test_admin_routing_preview_matches_actual_profile_composition(monkeypatch):
    from src.agent.profiles import AnswerProfile, snapshot
    from src.admin.profile_routes import preview_prompt, PromptRequest
    config = AnswerProfile(name='custom', routing_instructions='Use lookup for a specific symptom.')
    captured = {}
    def capture(**kw):
        captured.update(kw)
        return '{"query_type":"lookup","sub_tasks":[]}'
    monkeypatch.setattr(classifier, 'generate', capture)
    classify_query({'question':'What is documented?', 'answer_profile':snapshot('custom',1,config)})
    preview = preview_prompt('custom', PromptRequest(config=config))
    assert preview['routing_prompt'] == captured['system_prompt']
    assert 'first applicable rule' in captured['system_prompt']
    assert 'take precedence over optional team guidance' in captured['system_prompt']
    assert 'use LOOKUP even' not in captured['system_prompt']


def test_builtin_profiles_do_not_override_the_central_routing_rules():
    from src.agent.profile_store import default_book
    for entry in default_book()['profiles'].values():
        assert not entry['draft']['routing_instructions']


@pytest.mark.parametrize("reply", ["not json", LLMOutputLimitError("too long")])
def test_a_question_that_could_not_be_sorted_is_still_answered_with_a_warning(reply):
    """A broad question answered as a simple lookup covers less, so the person is told."""
    with patch("src.agent.classifier.generate", side_effect=[reply]):
        result = classify_query({"question": "compare all sites"})
    assert result["query_type"] == QueryType.LOOKUP
    assert "may be incomplete" in result["warnings"][0]


@pytest.mark.parametrize("question, intent", [
    # Asking how to do something needs instructions quoted from the documents.
    ("How do I add an edge router?", "procedure"),
    ("how do we roll out a new site", "procedure"),
    ("How do you set the time zone?", "procedure"),
    ("How do engineers request access?", "procedure"),
    ("How to add an edge router", "procedure"),
    ("How should the tunnels be tested?", "procedure"),
    ("How do the branches install updates?", "procedure"),
    # Asking how things behave doesn't, for one thing or for several.
    ("how does the hub VNet fit in?", ""),
    ("how do the hub and spoke VNets fit together? include diagrams", ""),
    ("How do tunnels fail over?", ""),
    ("How do they connect to each other?", ""),
    ("How do the hubs work?", "architecture"),
])
def test_only_a_request_for_instructions_is_a_procedure(question, intent):
    from src.agent.strategies.technical import technical_intent
    assert technical_intent(question) == intent
