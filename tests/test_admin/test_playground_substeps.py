"""Tests for the playground's live classify sub-step plumbing."""
import src.admin.routes as routes
from src.admin.routes import (
    _classify_substep_label, _record_substep, _step_detail,
)


def test_classify_substep_label_maps_sub_steps():
    assert _classify_substep_label("classify.hints") == "reading available data tables"
    assert _classify_substep_label("classify.llm") == "classifying question"
    assert _classify_substep_label("classify.strategy") == "checking strategy memory"


def test_classify_substep_label_empty_for_done_and_others():
    assert _classify_substep_label("classify.done") == ""
    assert _classify_substep_label("retrieve") == ""
    assert _classify_substep_label("classify") == ""


def test_record_substep_sets_and_clears_active_substep():
    routes._playground_jobs["q"] = {"active_substep": ""}
    _record_substep("q", "classify.strategy")
    assert routes._playground_jobs["q"]["active_substep"] == "checking strategy memory"
    _record_substep("q", "classify.done")              # done clears it
    assert routes._playground_jobs["q"]["active_substep"] == ""
    del routes._playground_jobs["q"]


def test_record_substep_unknown_query_is_noop():
    _record_substep("does-not-exist", "classify.llm")  # must not raise


def test_how_a_question_was_understood_names_kind_reason_and_searches():
    html = _step_detail("classify", {
        "query_type": "analytical", "reason": "asks for pay by grade",
        "sub_tasks": ["gs-13 pay"],
        "strategy_memory": {"overrode": True, "llm_pick": "lookup",
                            "memory_best": "analytical", "count": 7, "margin": 0.8},
    })
    assert "analytical" in html
    assert "asks for pay by grade" in html
    assert "gs-13 pay" in html
    assert "analytical instead of lookup" in html and "7 similar questions" in html


def test_what_worked_before_can_leave_the_choice_as_it_was():
    html = _step_detail("classify", {
        "query_type": "lookup", "reason": "a fact lookup", "sub_tasks": [],
        "strategy_memory": {"overrode": False, "llm_pick": "lookup", "reason": "no record"},
    })
    assert "kept lookup (no record)" in html


def test_every_step_has_a_name_people_can_read_also_in_the_browser():
    import re
    from pathlib import Path
    from src.admin.routes import STEPS_OF_ANSWERING
    root = Path(__file__).resolve().parents[2] / "src"
    steps = set(re.findall(r'graph\.add_node\("(\w+)"', (root / "agent/graph.py").read_text()))
    assert "retrieve" in steps and steps - {"merge"} <= set(STEPS_OF_ANSWERING)  # merge isn't shown
    script = re.search(r"const STEPS = \{(.*?)\};", (root / "admin/static/playground.js").read_text(), re.S)[1]
    assert dict(re.findall(r"(\w+): '([^']+)'", script)) == STEPS_OF_ANSWERING
    for step in STEPS_OF_ANSWERING:
        assert _step_detail(step, {"answer": "", "citations": []}).strip(), step
