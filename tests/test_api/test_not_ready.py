"""While the documents can't be searched, a question gets the reason instead of a general error."""
import pytest

from tests.test_api import test_openwebui_stream as chat
from src.audit import answers
from src.generation import rag_chain
from src.retrieval import index_model
from src.retrieval.services import NotAvailable


@pytest.fixture
def preparing():
    index_model._set(state=index_model.COMPUTING, done=340, total=1363)
    yield
    index_model.reset()


@pytest.mark.asyncio
async def test_a_question_is_told_how_far_the_work_is(preparing):
    with pytest.raises(NotAvailable, match="340 of 1,363"):
        await rag_chain.agent_query("which router?", ["engineering"], None, None)


@pytest.mark.asyncio
async def test_a_streamed_answer_says_it_too(preparing):
    text = "".join([part async for part in chat.direct()])
    assert "340 of 1,363" in text


def test_it_is_recorded_as_a_problem_of_the_search():
    assert answers._failure(NotAvailable("x")) == "search_unavailable"
    from src.audit.statistics import REASONS
    assert "search_unavailable" in REASONS
