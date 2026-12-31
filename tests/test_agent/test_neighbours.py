"""Every passage that is found brings the ones beside it along.

A document is cut into passages by length, so a list can go on in the next one.
"""
import re

import pytest

from src.agent import synthesizer
from src.config import settings
from src.retrieval.models import ChunkMetadata
from tests.test_agent.test_stored_tables import embed, library  # noqa: F401  real stores, made-up documents

QUESTION = "How are pumps replaced?"
STEPS = ["Pumps are replaced in this order:", "First drain the housing.", "Then undo the bolts.", "The desk is staffed all day."]


def add(library, texts, tier="medium", first=0, doc_id="guide", **where):
    library.store.upsert(texts, embed(texts), [ChunkMetadata(
        doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=first + i, start_char=i, acl_groups=["team"],
        chunk_size_tier=tier, **{"page": 1, "page_end": 1, **where}) for i in range(len(texts))])


def about_pumps(user_prompt, **k):
    """The model's choice: the passages that say something about replacing pumps."""
    return ", ".join(re.findall(r"\[Passage (\d+)\]\n(?:.*\n)?.*[Pp]umps are replaced", user_prompt)) or "NONE"


def given(pack):
    return [c.snippet for c in pack.citations]


@pytest.fixture
def only_best(library, monkeypatch):  # noqa: F811
    """Each search finds just the one passage that fits best, and only those about replacing pumps are useful."""
    search = library.store.hybrid_search
    monkeypatch.setattr(library.store, "hybrid_search", lambda **k: search(**{**k, "top_k": 1}))
    monkeypatch.setattr(library.store, "hybrid_search_reranked", lambda **k: search(**{**k, "top_k": 1}))
    monkeypatch.setattr("src.agent.strategies.search.generate", about_pumps)
    return library


@pytest.mark.asyncio
async def test_a_part_of_the_question_gets_the_rest_of_the_list(only_best):
    add(only_best, ["Pumps, page 3", "Lunch is at noon.", *STEPS])
    pack = await only_best.ask("Tell me about maintenance", parts=[QUESTION])
    assert given(pack)[0] == STEPS[0], "the passage that was found comes first"
    assert set(given(pack)) == {"Pumps, page 3", "Lunch is at noon.", *STEPS[:3]}, "two before and two after"


@pytest.mark.parametrize("tier, after", [("small", 2), ("medium", 1)])
def test_small_passages_get_more_of_what_follows(library, tier, after):  # noqa: F811
    """They hold half as much as the medium ones."""
    add(library, ["Pumps, page 3", "Lunch is at noon.", *STEPS], tier)
    found = [c for c in library.store.search(embed([QUESTION])[0], ["team"], top_k=9, tier=tier) if c.text == STEPS[0]]
    beside = library.store.neighbours(found)
    assert sorted(c.metadata.chunk_index for c in beside) == [1, 3, 4][:after + 1]
    assert all(c.beside for c in beside)
    both = [c for c in library.store.search(embed([QUESTION])[0], ["team"], top_k=9, tier=tier) if c.text in STEPS[:2]]
    assert not {c.text for c in library.store.neighbours(both)} & set(STEPS[:2]), "those were found themselves"


@pytest.mark.asyncio
async def test_the_pieces_of_a_large_drawing_bring_their_neighbours(only_best):
    for name, first in (("page-1", 0), ("page-2", 2)):
        add(only_best, [f"Pumps are replaced as {name} shows:", f"Drain the housing of {name}."], "medium", first,
            content_type="figure", figure_id=name)
    pack = await only_best.ask("Which pumps are replaced as page-1 shows?")
    assert given(pack) == ["Pumps are replaced as page-1 shows:", "Drain the housing of page-1."]


@pytest.mark.asyncio
async def test_a_description_is_not_the_neighbour_of_the_last_page(only_best):
    """Descriptions follow the text, and pictures follow the descriptions, but none of them goes on where it ends."""
    add(only_best, ["The desk is staffed.", STEPS[0]], page=8, page_end=9)
    add(only_best, ["A photo of a skyline."], first=2)
    add(only_best, ["A photo of a harbour."], first=3, content_type="figure", figure_id="f1", page=9)
    assert set(given(await only_best.ask(QUESTION, parts=[QUESTION + " "]))) == {"The desk is staffed.", STEPS[0]}


@pytest.mark.asyncio
async def test_neighbours_never_take_the_place_of_what_was_found(library, monkeypatch):  # noqa: F811
    monkeypatch.setattr("src.agent.strategies.search.generate", about_pumps)
    add(library, [f"Pumps are replaced, reason {n}. " + "x" * 400 if n % 3 == 0 else f"Lunch menu {n}. " + "y" * 400 for n in range(30)])
    search = library.store.hybrid_search
    monkeypatch.setattr(library.store, "hybrid_search", lambda **k: search(**{**k, "top_k": 10}))
    found = [f"reason {n}." for n in range(0, 30, 3)]

    pack = await library.ask("Tell me about maintenance", parts=[QUESTION])
    assert [next((r for r in found if r in text), "") for text in given(pack)[:10]] == found
    assert len(given(pack)) == 30

    monkeypatch.setattr(settings, "llm_max_context", 7400)
    pack = await library.ask("Tell me about maintenance", parts=[QUESTION])
    assert all(any(r in text for text in given(pack)) for r in found) and 10 < len(given(pack)) < 17
    assert not [w for w in pack.warnings if "excluded" in w], "what was found is all there"


@pytest.mark.asyncio
async def test_neighbours_do_not_make_weak_matches_drop_out(only_best):
    """With more than ten passages, those that fit far less than the best one are left out."""
    from src.retrieval.models import RetrievedChunk
    state = {"question": QUESTION, "retrieved_chunks": [
        RetrievedChunk(text=f"passage {n}", score=1.0 if n == 0 else 0.05, beside=n >= 8,
                       metadata=ChunkMetadata(doc_id="guide", filename="g.pdf", doc_type="pdf", chunk_index=n, start_char=0, acl_groups=["team"]))
        for n in range(16)]}
    assert len(given(synthesizer.build_evidence_pack(state))) == 16


@pytest.mark.asyncio
async def test_neighbours_are_added_for_every_question_but_not_ranked(only_best):
    add(only_best, STEPS, "medium")
    await only_best.ask(QUESTION, parts=["The desk is staffed all day"])
    assert not [c for c in only_best.reranked if c.beside]


@pytest.mark.asyncio
async def test_what_was_found_stays_when_its_neighbours_cannot_be_read(only_best, monkeypatch):
    add(only_best, STEPS)
    def unreadable(*a, **k):
        raise OSError("the store is busy")
    monkeypatch.setattr(only_best.store, "neighbours", unreadable)
    pack = await only_best.ask("Tell me about maintenance", parts=[QUESTION])
    assert STEPS[0] in given(pack) and STEPS[1] not in given(pack)


@pytest.mark.asyncio
async def test_documents_that_were_read_as_a_whole_need_no_neighbours(only_best):
    from src.agent.graph import _neighbours
    from src.retrieval.models import RetrievedChunk
    add(only_best, STEPS)
    [found] = only_best.store.hybrid_search(vector=embed([QUESTION])[0], text_query=QUESTION, user_groups=["team"])
    summary = RetrievedChunk(text="Read in full.", score=1.0, metadata=ChunkMetadata(
        doc_id="map-reduce", filename="guide.pdf", doc_type="synthesis", chunk_index=0, start_char=0, acl_groups=["team"]))
    assert [c.text for c in await _neighbours({"question": QUESTION, "retrieved_chunks": [found]}, only_best.store)] == [STEPS[1]]
    assert await _neighbours({"question": QUESTION, "retrieved_chunks": [found, summary]}, only_best.store) == []


@pytest.mark.asyncio
async def test_a_question_that_also_looks_for_pictures_gets_them_too(only_best, monkeypatch):
    from unittest.mock import AsyncMock
    pictures = AsyncMock(return_value=[])
    monkeypatch.setattr("src.figures.service.search_chunks", pictures)
    monkeypatch.setattr("src.figures.service.image_policy", lambda *a: 2)
    add(only_best, STEPS)
    pack = await only_best.ask("Tell me about maintenance", parts=[QUESTION])
    assert pictures.await_count == 1
    assert given(pack) == STEPS[:3]
