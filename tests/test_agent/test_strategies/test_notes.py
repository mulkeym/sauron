"""When the useful passages are too long together, the answer rests on notes about all of them."""
import re

import pytest

from src.agent import synthesizer
from src.agent.state import chunk_key
from src.agent.strategies import notes, search
from src.agent.strategies.document_reading import cite_passages, halves, sections
from src.audit import answers
from src.config import settings
from src.generation.llm_client import LLMConnectionError, LLMError, LLMOutputLimitError
from src.retrieval.models import ChunkMetadata, RetrievedChunk
from tests.test_agent.test_strategies.test_search import QUESTION, library, passage  # noqa: F401 (library is a fixture)


def facts(text):
    return set(re.findall(r"FACT-\w+-\d{3}", text))


def document(doc_id, passages, size=1000):
    """Every passage holds one fact that can be recognised later."""
    return [passage(doc_id, i, f"FACT-{doc_id}-{i:03d} FITS 0.9 HIT ", size) for i in range(passages)]


def citing(prompt):
    """Notes that name the passage each fact came from."""
    return "\n".join(f"- {fact} [Passage {n}]" for n, fact in re.findall(r"\[Passage (\d+)\]\n(FACT-\w+-\d{3})", prompt)) or "NO_RELEVANT_DATA"


@pytest.fixture
def reading(library, monkeypatch):  # noqa: F811
    """A model that notes every fact it is shown, and room for 12,000 characters of evidence."""
    library.requests, library.refuse, library.write = [], lambda prompt: None, citing

    def model(system_prompt, user_prompt, **k):
        library.requests.append(user_prompt)
        if error := library.refuse(user_prompt):
            raise error
        return library.write(user_prompt)
    monkeypatch.setattr(notes, "generate", model)
    monkeypatch.setattr(settings, "llm_max_context", 12_000)
    monkeypatch.setattr(settings, "map_doc_char_budget", 5_000)
    return library


def notes_of(result):
    return {c.metadata.filename: c.text for c in result["retrieved_chunks"] if c.metadata.doc_id == "map-reduce"}


def pack(result, **state):
    return synthesizer.build_evidence_pack({**result, "question": QUESTION, **state})


@pytest.mark.asyncio
async def test_no_notes_are_made_if_everything_fits(library):  # noqa: F811
    library.passages = document("north", 30)
    result = await library.run()
    assert notes_of(result) == {} and result["warnings"] == [] and result["search"]["in_notes"] == []
    assert len(facts(pack(result).context)) == 30


def summarized(passages, size=2000):
    """Every stored passage of a file starts with the same summary of the file."""
    for c in passages:
        c.text = f"Document: {c.metadata.filename} (type: pdf)\nSummary: {('ABOUT-' + c.metadata.doc_id).ljust(size, '.')}\n\n{c.text}"
    return passages


@pytest.mark.asyncio
async def test_the_summary_every_passage_repeats_does_not_count_as_text_to_read(library):  # noqa: F811
    library.passages = summarized(document("north", 50) + document("south", 10))
    result = await library.run()  # 180,000 characters as stored, 60,000 of their own
    assert notes_of(result) == {}
    evidence = pack(result)
    assert len(facts(evidence.context)) == 60 and evidence.warnings == []
    assert [evidence.model_context.count(f"ABOUT-{name}") for name in ("north", "south")] == [1, 1]
    assert len(evidence.context) < 75_000


@pytest.mark.asyncio
async def test_a_source_keeps_the_text_it_was_stored_with(library):  # noqa: F811
    library.passages = summarized(document("north", 3))
    evidence = pack(await library.run())
    assert [c.snippet for c in evidence.citations] == [c.text for c in library.passages]


def only(passages, room, monkeypatch):
    monkeypatch.setattr(settings, "llm_max_context", room)
    return pack({"retrieved_chunks": passages, "technical_context_keys": [repr(chunk_key(c)) for c in passages]})


def test_the_summary_comes_with_the_first_passage_that_fits(library, monkeypatch):  # noqa: F811
    evidence = only(summarized([*document("north", 1, 5_000), passage("north", 1, "FACT-north-001 ", 500)], 600), 2_500, monkeypatch)
    assert facts(evidence.context) == {"FACT-north-001"} and evidence.context.count("ABOUT-north") == 1


def test_a_passage_is_never_left_out_to_make_room_for_the_summary(library, monkeypatch):  # noqa: F811
    evidence = only(summarized(document("north", 1), 2_000), 2_500, monkeypatch)
    assert facts(evidence.context) == {"FACT-north-000"} and "ABOUT-north" not in evidence.context and evidence.warnings == []


@pytest.mark.asyncio
async def test_the_notes_cover_every_useful_passage_file_by_file(reading):
    reading.passages = document("north", 60) + document("south", 20)
    result = await reading.run()
    made = notes_of(result)
    assert set(made) == {"north.pdf", "south.pdf"}
    assert len(facts(made["north.pdf"])) == 60 and len(facts(made["south.pdf"])) == 20
    assert all(len(r) < 6_500 for r in reading.requests)
    evidence = pack(result)
    assert len(facts(evidence.context)) == 80 and len(evidence.record) + len(evidence.context) <= 12_000
    [notice] = evidence.warnings
    assert notice == ("The 80 passages found in 2 files are too long together for the model to take in at once. Sauron summarized what "
                      "they say about your question, file by file: north.pdf, south.pdf. For exact wording, open the cited source.")
    assert answers.gap(notice) == "" and "there are notes on all of them" in evidence.record


@pytest.mark.asyncio
async def test_the_passages_behind_the_notes_lead_and_every_file_gets_its_turn(reading):
    reading.passages = document("north", 60) + document("south", 20)
    evidence = pack(await reading.run())
    originals = [c for c in evidence.citations if c.source_kind == "document"]
    assert {c.doc_id for c in originals[:2]} == {"north", "south"}
    # Each note points at the original, under the name the model will see for it.
    fact = next(iter(facts(originals[0].snippet)))
    [alias] = re.findall(rf"- {fact} \(page {int(fact[-3:]) + 1}\) \[(E\d+)\]", evidence.model_context)
    [cited] = [c for c in evidence.citations if c.evidence_id == evidence.aliases[alias]]
    assert cited.source_kind == "document" and fact in cited.snippet
    assert "[Passage" not in evidence.context


@pytest.mark.asyncio
async def test_instructions_are_never_summarized(reading):
    reading.passages = document("north", 60)
    result = await search.retrieve({"question": QUESTION, "user_groups": ["ALL"], "stands_alone": True}, reading.store, may_summarize=False)
    assert notes_of(result) == {} and reading.requests == []
    [warning] = pack(result, technical_intent="procedure").warnings
    assert re.match(r"\d+ of the 60 passages found didn't fit, so this answer may be incomplete", warning)


@pytest.mark.asyncio
async def test_a_part_with_too_much_to_note_is_read_in_smaller_parts(reading):
    reading.passages = document("north", 24)
    reading.refuse = lambda prompt: LLMOutputLimitError("output limit") if len(facts(prompt)) > 3 else None
    result = await reading.run()
    assert len(facts(notes_of(result)["north.pdf"])) == 24 and result["warnings"] == []


@pytest.mark.asyncio
async def test_what_could_not_be_read_is_reported(reading):
    reading.passages = document("north", 24)
    reading.refuse = lambda prompt: LLMError("bad reply") if "FACT-north-000" in prompt else None
    result = await reading.run()
    assert "FACT-north-023" in notes_of(result)["north.pdf"] and "(Only 5 of 6 sections were read.)" in notes_of(result)["north.pdf"]
    [warning] = result["warnings"]
    assert "north.pdf (5 of 6 sections read)" in warning and answers.gap(warning) == "documents_unread"


@pytest.mark.asyncio
async def test_only_the_part_that_failed_is_read_again(reading):
    reading.passages = document("north", 24)
    failures = [LLMConnectionError("dropped")]
    reading.refuse = lambda prompt: failures.pop() if "FACT-north-000" in prompt and failures else None
    result = await reading.run()
    assert len(facts(notes_of(result)["north.pdf"])) == 24 and len(reading.requests) == 7 and result["warnings"] == []


@pytest.mark.asyncio
async def test_no_reading_starts_after_the_time_limit(reading):
    passages = document("north", 24)
    made, kept, warnings = await notes.make_notes(QUESTION, passages, until=0, activity=lambda *a: None)
    assert made == [] and reading.requests == [] and kept == passages
    assert warnings == ["Not everything was read, so this answer may be incomplete: north.pdf (not read). The search reached its time limit. "
                        "Ask about this file alone to cover the rest."]


@pytest.mark.asyncio
async def test_a_search_that_ran_out_of_time_starts_no_notes(reading, monkeypatch):
    clock = iter(range(0, 10_000, 10))
    monkeypatch.setattr(search, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(clock))}))
    monkeypatch.setattr(settings, "search_time_limit_seconds", 45)
    reading.passages = document("north", 100)
    result = await reading.run()
    assert result["search"]["stopped"] and notes_of(result) == {} and reading.requests == []
    stopped, left_out = pack(result).warnings
    assert "stopped at its time limit" in stopped and "passages found didn't fit" in left_out


@pytest.mark.asyncio
async def test_notes_without_anything_are_left_out(reading):
    reading.passages = document("north", 24)
    reading.write = lambda prompt: "NO_RELEVANT_DATA. The document covers printers."
    result = await reading.run()
    assert notes_of(result) == {} and len(result["retrieved_chunks"]) == 24
    assert "passages found didn't fit" in pack(result).warnings[0]  # nothing covers them now
    reading.write = lambda prompt: "Site A uplink: 10G.\nNO_RELEVANT_DATA for site B."
    assert "10G" in notes_of(await reading.run())["north.pdf"]


@pytest.mark.asyncio
async def test_notes_that_are_too_long_are_combined_until_they_fit(reading):
    def write(prompt):
        found = " ".join(sorted(facts(prompt)))
        return "Combined: " + found if "Combine these" in prompt else found.ljust(2500, ".")
    reading.write = write
    for name in "abcdef":
        reading.passages += document(name, 4)
    result = await reading.run()
    text = "\n".join(c.text for c in result["retrieved_chunks"] if c.metadata.doc_id == "map-reduce")
    assert len(facts(text)) == 24 and len(text) <= 7_200
    assert result["warnings"] == ["The summaries of 6 files were still too large, so Sauron shortened them once more. "
                                  "Small details may be missing. A narrower question gives more detail."]


@pytest.mark.asyncio
async def test_notes_that_cannot_be_combined_are_cut_with_a_warning(reading):
    reading.write = lambda prompt: "n" * 2500
    reading.refuse = lambda prompt: LLMError("bad reply") if "Combine these" in prompt else None
    for name in "abcdef":
        reading.passages += document(name, 4)
    result = await reading.run()
    assert 0 < sum(map(len, notes_of(result).values())) <= 7_200
    assert result["warnings"] == [synthesizer.NOTES_CUT] and answers.gap(synthesizer.NOTES_CUT) == "documents_unread"


# --- From notes back to the original passages -----------------------------

@pytest.mark.parametrize("written, used", [
    ("[Passage 3]", [2]), ("[Passages 1, 3]", [0, 2]), ("[Passage 1; Passage 3]", [0, 2]), ("[Passage 1 and 2]", [0, 1]),
    ("[Passage 2-4]", [1, 2, 3]), ("[Passage 2, page 4]", [1]), ("[Passage 99]", []), ("[Passage 1-9999]", [0])])
def test_the_ways_a_model_names_passages(written, used):
    text, found = cite_passages(f"10G {written}.", ["Ea", "Eb", "Ec", "Ed"])
    assert found == used
    assert text == "10G " + " ".join(f"[{'Ea Eb Ec Ed'.split()[i]}]" for i in used) + "."


def test_notes_give_the_page_of_each_passage_they_name():
    text, _ = cite_passages("10G [Passage 1]. 5G [Passages 2, 3].", ["Ea", "Eb", "Ec"], ["page 7", "pages 8–9", ""])
    assert text == "10G (page 7) [Ea]. 5G (pages 8–9) [Eb] [Ec]."


def test_a_section_cut_in_two_still_names_its_passages():
    [text] = sections(document("north", 4), 10_000)
    first, second = halves(text)
    assert first.startswith("[Passage 1]") and second.startswith("[Passage 3]")
    [text] = sections([passage("north", 0, "word " * 400)], 10_000)
    assert all(part.startswith("[Passage 1]\n") for part in halves(text))
    assert all(part.startswith("[Passage 1]\n") for part in sections([passage("north", 0, "word " * 400)], 500))


def test_one_very_long_passage_is_split_without_losing_text():
    text = "".join(f"FACT-guide-{i:03d} ".ljust(100, "x") for i in range(120))
    parts = sections([passage("guide", 0, text)], 5_000)
    assert len(parts) > 1 and len(facts("\n".join(parts))) >= 118  # at most a fact that straddles a cut


# --- What reaches the final answer ----------------------------------------

def note(name, index=0, text=None):
    return RetrievedChunk(text=text or f"[{name}.pdf]:\nnotes about {name}", score=1.0, metadata=ChunkMetadata(
        doc_id="map-reduce", filename=f"{name}.pdf", doc_type="synthesis", chunk_index=index, start_char=0, acl_groups=["ALL"]))


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_max_context", 20_000)


def test_original_passages_never_crowd_out_the_notes(small):
    passages = document("north", 30) + document("south", 30)
    state = {"retrieved_chunks": [note("north"), note("south", 1), *passages], "search": {
        "files": 2, "ranked": 60, "checked": 60, "useful": 60, "names": ["north.pdf", "south.pdf"], "stopped": False,
        "in_notes": [repr(chunk_key(c)) for c in passages]}}
    evidence = pack(state)
    assert "notes about north" in evidence.context and "notes about south" in evidence.context
    assert evidence.context.index("FACT-north-000") < evidence.context.index("notes about north")  # originals still lead
    assert len(evidence.record) + len(evidence.context) <= 20_000
    [notice] = evidence.warnings
    assert "summarized what they say" in notice and "incomplete" not in notice


def test_a_note_whose_passage_did_not_fit_names_no_passage(small):
    evidence = pack({"retrieved_chunks": [note("north", text="[north.pdf]:\nnotes about north [E0123456789ab]")]})
    assert "notes about north" in evidence.model_context and "0123456789ab" not in evidence.model_context


@pytest.mark.parametrize("quote, accepted", [("moves to satellite", True), ("moves to fibre", False), ("my own words", False)])
def test_a_quote_cited_to_notes_is_checked_against_the_document(small, monkeypatch, quote, accepted):
    monkeypatch.setattr(settings, "llm_max_context", 400)  # room for the notes, not the original
    state = {"question": QUESTION, "relevant_doc_ids": ["north"], "retrieved_chunks": [
        note("north", text="[north.pdf]:\nmy own words"), passage("north", 0, "Traffic moves to satellite. " + "x" * 400),
        passage("other", 0, "It moves to fibre. " + "x" * 400)]}
    evidence = synthesizer.build_evidence_pack(state)
    [notes_] = evidence.citations
    result = synthesizer.finalize_answer(state, f'The site "{quote}" [{notes_.evidence_id}].', evidence)
    assert (result["response_kind"] == "answer") is accepted
