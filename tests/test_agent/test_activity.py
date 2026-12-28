"""Steps of an answer, reported while they happen."""
from unittest.mock import MagicMock

import pytest

from src.agent import quote_support, synthesizer
from src.agent.profiles import AnswerProfile, snapshot
from src.agent.synthesizer import EvidencePack, synthesize_answer
from tests.test_agent.test_quote_support import citation
from tests.test_agent.test_strategies.test_long_documents import QUESTION, document, library  # noqa: F401


def recorder():
    seen = []
    return seen, lambda name, detail=None: seen.append((name, detail))


@pytest.fixture
def state(monkeypatch):
    pack = EvidencePack(context="c", model_context="[E1] " + citation().snippet, aliases={"E1": "Etext"},
                        citations=[citation(), citation("Eother", "More."), citation("Enotes", "Notes.", )])
    pack.citations[2].doc_id, pack.citations[2].filename = "map-reduce", "Several documents"
    monkeypatch.setattr(synthesizer, "build_evidence_pack", lambda _: pack)
    monkeypatch.setattr(quote_support, "retrieve_quote_support", lambda *a: None)
    seen, activity = recorder()
    return {"question": "when to restore?", "activity": activity, "seen": seen,
            "answer_profile": snapshot("test", 1, AnswerProfile(name="test"))}


def test_an_answer_reports_what_it_found_and_what_it_writes(state, monkeypatch):
    def model(on_text, **kwargs):
        on_text("Restore ")
        return "SAURON_STATUS: answer\nRestore after 90 seconds [E1]."
    monkeypatch.setattr(synthesizer, "generate", model)
    assert synthesize_answer(state)["response_kind"] == "answer"
    assert state["seen"] == [("found", {"passages": 3, "documents": ["guide.pdf"]}),
                             ("draft", {"text": "Restore "}), ("checking", None)]


def test_a_rewrite_says_why(state, monkeypatch):
    monkeypatch.setattr(synthesizer, "generate", MagicMock(side_effect=[
        'SAURON_STATUS: answer\n"The status must be made ready first" [E1].', "SAURON_STATUS: answer\nRestore it [E1]."]))
    synthesize_answer(state)
    assert [name for name, _ in state["seen"]] == ["found", "checking", "rewriting", "checking"]
    assert state["seen"][2] == ("rewriting", {"reason": "unsupported_quote"})


def test_without_a_watcher_the_model_is_asked_as_before(state, monkeypatch):
    model = MagicMock(return_value="SAURON_STATUS: answer\nRestore it [E1].")
    monkeypatch.setattr(synthesizer, "generate", model)
    del state["activity"]
    synthesize_answer(state)
    assert "on_text" not in model.call_args.kwargs


@pytest.mark.asyncio
async def test_long_documents_report_each_section_read(library):  # noqa: F811
    from src.agent.strategies import map_reduce
    library.docs["guide"] = document("guide", 12)
    seen, activity = recorder()
    await map_reduce.retrieve_map_reduce(
        {"question": QUESTION, "user_groups": ["ALL"], "activity": activity}, vector_store=library.store)
    reading = [detail for name, detail in seen if name == "reading"]
    total = reading[0]["total"]
    assert total > 1
    assert [r["done"] for r in reading] == list(range(total + 1))
    assert {r["document"] for r in reading[1:]} == {"guide.pdf"}


@pytest.mark.asyncio
async def test_the_watcher_reaches_every_step(monkeypatch):
    from src.agent import graph
    given = {}

    class Compiled:
        async def astream(self, state, stream_mode):
            given.update(state)
            yield {"merge": {}}
    monkeypatch.setattr(graph, "create_agent_graph", lambda **kwargs: Compiled())
    _, activity = recorder()
    await graph.run_agent_streamed("q", ["g"], None, None, activity=activity)
    assert given["activity"] is activity
    from src.agent.state import AgentState
    assert "activity" in AgentState.__annotations__, "LangGraph drops keys it does not know"
