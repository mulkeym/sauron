"""The search finds everything that belongs in an answer, without reading everything."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent import synthesizer
from src.agent.state import chunk_key
from src.agent.strategies import notes, search
from src.audit import answers
from src.config import settings
from src.generation.llm_client import LLMConnectionError, LLMError
from src.retrieval import reranker, services
from src.retrieval.models import ChunkMetadata, RetrievedChunk

QUESTION = "which sites have a satellite uplink"


def passage(doc_id, index, text, size=200, **metadata):
    return RetrievedChunk(text=text.ljust(size, "."), score=0.0, metadata=ChunkMetadata(**{
        "doc_id": doc_id, "filename": f"{doc_id}.pdf", "doc_type": "pdf", "chunk_index": index, "start_char": index * 1000,
        "acl_groups": ["ALL"], "page": index + 1, **metadata}))


@pytest.fixture
def library(monkeypatch):
    """A store that returns its passages in the given order, a reranker, and a model.

    A passage says itself what it is: "FITS 0.8" is its score, and "HIT" marks what the model finds useful."""
    lib = SimpleNamespace(passages=[], searches=[], asked=[], how=[], ranked=[], reply=None, beside=[])

    def hybrid_search(**k):
        lib.searches.append(k)
        allowed = [c for c in lib.passages if k["doc_ids"] is None or c.metadata.doc_id in k["doc_ids"]]
        return [c.model_copy(deep=True) for c in allowed[:k["top_k"]]]

    def fit(question, texts):
        lib.ranked.append((question, len(texts)))
        return [float(re.search(r"FITS (-?\d\.\d+)", t)[1]) if "FITS" in t else 0.0 for t in texts]

    def model(system_prompt, user_prompt, **k):
        lib.asked.append(user_prompt)
        lib.how.append(k)
        if lib.reply:
            return lib.reply(user_prompt)
        numbers = [n for n, text in re.findall(r"\[Passage (\d+)\]\n(.*?)(?=\n\n\[Passage|\n\nReply|\Z)", user_prompt, re.S) if "HIT" in text]
        return ", ".join(numbers) or "NONE"
    lib.store = MagicMock(hybrid_search=hybrid_search, fit=fit, neighbours=lambda chunks, window=0: list(lib.beside))
    def no_notes(**k):
        raise AssertionError("No notes were expected.")
    monkeypatch.setattr(search, "generate", model)
    monkeypatch.setattr(notes, "generate", no_notes)
    monkeypatch.setattr(search, "embed_queries", lambda texts: [[0.1] for _ in texts])
    monkeypatch.setattr(search, "get_feedback_boosts", AsyncMock(return_value={"boosted": 0.4}))
    monkeypatch.setattr("src.retrieval.prf.expand_query_with_prf", AsyncMock(side_effect=lambda q, v, *a: (q, v)))
    monkeypatch.setattr("src.retrieval.dates.documents_of_date", lambda question, groups: None)
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_concurrency", 1)
    monkeypatch.setattr(settings, "rerank_mode", "local")
    monkeypatch.setattr(settings, "search_time_limit_seconds", 900)
    monkeypatch.setattr(settings, "llm_max_context", 200_000)
    services.forget()

    async def run(**state):
        return await search.retrieve({"question": QUESTION, "user_groups": ["ALL"], "stands_alone": True, **state}, lib.store)
    lib.run = run
    return lib


def found(result):
    return {(c.metadata.doc_id, c.metadata.chunk_index) for c in result["retrieved_chunks"] if "HIT" in c.text}


def many(total, hits, falling=True):
    """Passages in the order of the search. Those at the places in ``hits`` are useful."""
    return [passage(f"doc{i % 40}", i, f"FITS {1 - i / total if falling else 0.5:.4f} {'HIT' if i in hits else ''}") for i in range(total)]


# --- How far it looks ------------------------------------------------------

@pytest.mark.asyncio
async def test_a_list_is_found_completely_however_long_it_is(library, monkeypatch):
    monkeypatch.setattr(settings, "llm_max_context", 1_000_000)
    library.passages = many(2000, set(range(0, 700)))
    result = await library.run()
    assert len(found(result)) == 700
    assert result["search"]["useful"] == 700 and result["search"]["ranked"] < 2000
    assert [s["top_k"] for s in library.searches] == [120, 240, 480, 960]


@pytest.mark.asyncio
async def test_a_single_fact_needs_only_a_few_passages(library):
    library.passages = [passage("site", 0, "FITS 0.99 HIT"), *(passage("other", i, f"FITS {0.1 - i / 10000:.4f}") for i in range(1, 500))]
    result = await library.run()
    assert found(result) == {("site", 0)}
    assert len(library.searches) == 1 and len(library.asked) <= 3


@pytest.mark.asyncio
async def test_one_batch_without_anything_is_not_the_end(library):
    empty = set(range(12, 24))
    library.passages = many(120, set(range(36)) - empty)
    assert len(found(await library.run())) == 24


@pytest.mark.asyncio
async def test_it_checks_at_least_everything_above_the_knee(library):
    """Forty passages fit about equally well, and only the last of them is useful."""
    library.passages = [passage("a", i, f"FITS {0.9 - i / 1000:.4f} {'HIT' if i == 39 else ''}") for i in range(40)]
    library.passages += [passage("b", i, f"FITS {0.1 - i / 10000:.4f}") for i in range(80)]
    assert found(await library.run()) == {("a", 39)}


@pytest.mark.asyncio
async def test_if_nothing_fits_it_looks_once_more_and_then_passes_on_the_closest(library):
    library.passages = many(1000, set())
    result = await library.run()
    assert [s["top_k"] for s in library.searches] == [120, 240]
    closest = result["retrieved_chunks"]
    assert closest and not any(c.unsure for c in closest)
    assert result["technical_context_keys"] == [] and result["warnings"] == []
    record = synthesizer.build_evidence_pack({**result, "question": QUESTION}).record
    assert "None of the" in record and "clearly answers the question" in record


@pytest.mark.asyncio
async def test_an_answer_profile_sets_how_many_passages_it_starts_with(library, monkeypatch):
    monkeypatch.setattr("src.agent.profiles.retrieval_limit", lambda state, name, fallback: {"search": 60, "window": 1}[name])
    library.passages = many(500, {0})
    await library.run()
    assert library.searches[0]["top_k"] == 60


@pytest.mark.asyncio
async def test_no_more_calls_side_by_side_than_are_needed_anyway(library, monkeypatch):
    monkeypatch.setattr(settings, "llm_concurrency", 16)
    library.passages = [passage("site", 0, "FITS 0.99 HIT"), *(passage("other", i, f"FITS {0.1 - i / 10000:.4f}") for i in range(1, 500))]
    await library.run()
    assert len(library.asked) <= 4


# --- What counts as useful -------------------------------------------------

def test_the_knee_is_where_the_scores_stop_falling_fast():
    assert search.knee([.9, .88, .86, .85, .2, .15, .1, .05, .01]) == 4
    assert search.knee([]) == 0 and search.knee([.5]) == 1 and search.knee([.5, .1]) == 2
    assert search.knee([.5] * 10) == 1


@pytest.mark.parametrize("reply, numbers", [
    ("1, 3", {0, 2}), ("Passages 2-4", {1, 2, 3}), ("NONE", set()), ("None of the passages 1 to 12 counts.", set()),
    ("**NONE**", set()), ("[Passage 2]", {1}), ("99", None), ("I can't tell.", None), ("", None), ("0", None), ("11, 12, 13", {10, 11})])
def test_the_ways_a_model_names_what_counts(reply, numbers):
    assert search._numbers(reply, 12) == numbers


@pytest.mark.asyncio
async def test_passages_are_judged_without_the_summary_every_passage_of_a_file_repeats(library):
    library.passages = [passage("site", 0, "Document: site.pdf (type: pdf)\nSummary: All sites have HIT uplinks.\n\nFITS 0.9 only fibre",
                                section_title="Uplinks")]
    result = await library.run()
    assert found(result) == {("site", 0)} and result["search"]["useful"] == 0
    assert "site.pdf\nUplinks\nFITS 0.9 only fibre" in library.asked[0] and "All sites have" not in library.asked[0]


@pytest.mark.asyncio
async def test_useful_passages_lead_the_evidence_and_the_others_follow(library):
    library.passages = [passage("a", 0, "FITS 0.95"), passage("b", 0, "FITS 0.80 HIT"), passage("c", 0, "FITS 0.90 HIT"),
                        *(passage("d", i, f"FITS {0.1 - i / 1000:.3f}") for i in range(30))]
    result = await library.run()
    names = [c.doc_id for c in synthesizer.build_evidence_pack({**result, "question": QUESTION}).citations]
    assert names[:3] == ["c", "b", "a"] and "d" not in names


@pytest.mark.parametrize("useful", [5, 20])
@pytest.mark.asyncio
async def test_what_the_model_found_nothing_in_never_outweighs_what_it_did(library, useful):
    """A few of the best ones come along, in case the model was wrong about them. More would only take time and distract."""
    library.passages = [passage("a", i, f"FITS {0.9 - i / 1000:.3f} {'HIT' if i % 2 == 0 and i < 2 * useful else ''}") for i in range(60)]
    library.passages += [passage("b", i, "FITS 0.01") for i in range(60)]
    unsure = [c.metadata.chunk_index for c in (await library.run())["retrieved_chunks"] if c.unsure]
    nothing = [i for i in range(60) if i % 2 or i >= 2 * useful]
    assert unsure == nothing[:max(search.BATCH, useful)]


@pytest.mark.asyncio
async def test_only_useful_passages_that_did_not_fit_are_a_gap(library, monkeypatch):
    library.passages = [passage("a", i, f"FITS {0.9 - i / 1000:.3f} {'HIT' if i < 5 else ''}", 1000) for i in range(30)]
    library.passages += [passage("b", i, "FITS 0.01") for i in range(60)]
    result = await library.run()
    state = {**result, "question": QUESTION}
    assert sum(c.unsure for c in result["retrieved_chunks"]) == search.BATCH
    monkeypatch.setattr(settings, "llm_max_context", 8_000)
    assert synthesizer.build_evidence_pack(state).warnings == []
    monkeypatch.setattr(settings, "llm_max_context", 4_000)
    [warning] = synthesizer.build_evidence_pack(state).warnings
    assert re.match(r"\d of the 5 passages found didn't fit, so this answer may be incomplete", warning)
    assert answers.gap(warning) == "documents_unread"


# --- Questions with several parts ------------------------------------------

@pytest.mark.asyncio
async def test_every_part_of_a_question_is_searched_for(library):
    def fit(question, texts):
        return [0.9 if question == "the price of the router" and "router costs" in t else 0.5 if "uplink" in t else 0.01 for t in texts]
    library.store.fit = fit
    library.passages = [passage("uplinks", i, "uplink HIT") for i in range(3)] + [passage("noise", i, "noise") for i in range(100)]
    price = passage("prices", 0, "the router costs 100 HIT")
    normal = library.store.hybrid_search
    library.store.hybrid_search = lambda **k: [price] if k["text_query"] == "the price of the router" else normal(**k)
    result = await library.run(sub_tasks=[QUESTION, "the price of the router"])
    assert ("prices", 0) in found(result) and result["technical_context_keys"][0] == repr(chunk_key(price))
    assert [s["text_query"] for s in library.searches] == [QUESTION]


@pytest.mark.asyncio
async def test_a_day_in_the_question_limits_the_search_to_its_documents(library, monkeypatch):
    monkeypatch.setattr("src.retrieval.dates.documents_of_date", lambda question, groups: ["doc1", "doc2", "secret"])
    library.passages = many(100, {1, 2, 3})
    await library.run(allowed_doc_ids=["doc1", "doc2", "doc3"])
    assert library.searches[0]["doc_ids"] == ["doc1", "doc2"]
    library.searches.clear()
    await library.run(allowed_doc_ids=["doc1"], edition_decisions={"doc1": {"revision": "B"}})
    assert library.searches[0]["doc_ids"] == ["doc1"]


# --- Limits and failures ---------------------------------------------------

@pytest.mark.asyncio
async def test_likely_passages_that_were_not_checked_in_time_are_used_anyway(library, monkeypatch):
    clock = iter(range(0, 100_000, 100))
    monkeypatch.setattr(search, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(settings, "search_time_limit_seconds", 350)
    library.passages = [passage("a", i, f"FITS {0.9 - i / 1000:.3f} HIT") for i in range(60)] + [passage("b", i, "FITS 0.01") for i in range(60)]
    result = await library.run()
    assert result["search"]["checked"] == 36
    assert {c.metadata.chunk_index for c in result["retrieved_chunks"] if c.unsure} == set(range(36, 60))


@pytest.mark.asyncio
async def test_the_time_limit_ends_the_search_and_the_answer_says_so(library, monkeypatch):
    clock = iter(range(0, 100_000, 100))
    monkeypatch.setattr(search, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(settings, "search_time_limit_seconds", 350)
    library.passages = many(500, set(range(500)))
    result = await library.run()
    assert result["search"]["checked"] == 36 and len(found(result)) >= 36
    [notice] = result["warnings"]
    assert notice.startswith("The search stopped at its time limit of 5 min 50 s, so this answer may be incomplete. By then, 36 of the 120")
    assert answers.gap(notice) == "search_stopped"
    assert "stopped at its time limit" in synthesizer.build_evidence_pack({**result, "question": QUESTION}).record


@pytest.mark.asyncio
async def test_without_a_limit_it_takes_the_time_it_needs(library, monkeypatch):
    clock = iter(range(0, 100_000_000, 10_000))
    monkeypatch.setattr(search, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(settings, "search_time_limit_seconds", 0)
    library.passages = many(500, set(range(500)))
    result = await library.run()
    assert len(found(result)) == 500 and result["warnings"] == []


@pytest.mark.asyncio
async def test_checking_passages_needs_little_thinking(library):
    library.passages = many(120, {0})
    await library.run()
    assert library.how and all(k["brief"] for k in library.how)


@pytest.mark.asyncio
async def test_a_batch_the_model_gave_no_usable_reply_for_is_kept(library):
    library.passages = many(120, {0, 1, 30})
    replies = iter(["What do you mean?"])
    usual = search.generate

    def reply(prompt):
        library.reply = None
        return next(replies)
    library.reply = reply
    result = await library.run()
    assert usual is search.generate and found(result) == {("doc0", 0), ("doc1", 1), ("doc30", 30)}
    [notice] = result["warnings"]
    assert notice == "The model couldn't tell whether 12 passages fit the question. They were used anyway." and answers.gap(notice) == ""


@pytest.mark.asyncio
async def test_a_model_that_never_gives_a_usable_reply_is_not_asked_for_ever(library):
    def refuse(prompt):
        raise LLMError("bad reply")
    library.reply = refuse
    library.passages = [passage("a", i, f"FITS {0.9 - i / 1000:.3f} HIT") for i in range(60)] + [passage("b", i, "FITS 0.01") for i in range(900)]
    result = await library.run()
    assert len(library.asked) == search.GIVE_UP and len(library.searches) == 1
    assert len(found(result)) == 60  # up to the knee, as the reranker ordered them


@pytest.mark.asyncio
async def test_without_a_model_the_question_fails_at_once(library):
    def gone(prompt):
        raise LLMConnectionError("no route to host")
    library.reply = gone
    library.passages = many(100, {0})
    with pytest.raises(LLMConnectionError):
        await library.run()


@pytest.mark.asyncio
async def test_the_outside_reranker_is_used_whatever_its_scale(library, monkeypatch):
    monkeypatch.setattr(settings, "rerank_mode", "api")
    monkeypatch.setattr(settings, "rerank_api_url", "http://reranker.test")
    monkeypatch.setattr(reranker, "ask", lambda question, texts, **k: [-3.4 if "HIT" in t else -3.8 for t in texts])
    library.passages = many(120, {50, 100})
    result = await library.run()
    assert library.ranked == [] and result["warnings"] == []
    assert len(library.asked) == 3  # both useful ones were in the first batch
    scores = [c.score for c in result["retrieved_chunks"]]
    assert max(scores) == 1 and min(scores) >= 0


@pytest.mark.asyncio
async def test_the_built_in_reranker_stands_in_and_the_answer_says_so(library, monkeypatch):
    monkeypatch.setattr(settings, "rerank_mode", "api")
    monkeypatch.setattr(settings, "rerank_api_url", "http://reranker.test")

    def ask(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(reranker, "ask", ask)
    library.passages = many(120, {0, 1})
    result = await library.run()
    assert len(found(result)) == 2 and result["warnings"] == [reranker.FELL_BACK]


@pytest.mark.asyncio
async def test_without_any_reranker_the_order_of_the_search_has_to_do(library):
    def broken(question, texts):
        raise RuntimeError("no model")
    library.store.fit = broken
    library.passages = many(120, {0, 5, 20})
    result = await library.run()
    assert len(found(result)) == 3
    [notice] = result["warnings"]
    assert notice.startswith("The reranker failed")


# --- What comes with it ----------------------------------------------------

@pytest.mark.asyncio
async def test_a_narrow_question_gets_the_text_around_what_was_found(library):
    library.passages = [passage("site", 5, "FITS 0.9 HIT"), *(passage("x", i, "FITS 0.01") for i in range(50))]
    library.beside = [passage("site", 6, "goes on here"), passage("site", 5, "FITS 0.9 HIT")]
    result = await library.run()
    [around] = [c for c in result["retrieved_chunks"] if c.beside]
    assert around.metadata.chunk_index == 6
    library.passages = many(200, set(range(40)))
    assert not any(c.beside for c in (await library.run())["retrieved_chunks"])


@pytest.mark.asyncio
async def test_it_tells_how_far_it_is(library):
    told = []
    library.passages = many(120, {0, 1, 13})
    await library.run(activity=lambda name, detail=None: told.append((name, detail)))
    assert told[0] == ("checked", {"checked": 12, "useful": 2}) and told[1] == ("checked", {"checked": 24, "useful": 3})


@pytest.mark.asyncio
async def test_what_later_steps_need_is_there(library):
    library.passages = many(120, {0, 40})
    result = await library.run(retrieval_attempts=1)
    assert result["feedback_boosts"] == {"boosted": 0.4} and result["retrieval_attempts"] == 2
    assert result["relevant_doc_ids"] == ["doc0"] and result["search"]["names"] == ["doc0.pdf"]


@pytest.mark.asyncio
async def test_a_library_without_a_match_gives_an_empty_result(library):
    result = await library.run(allowed_doc_ids=[])
    assert result["retrieved_chunks"] == [] and result["search"]["ranked"] == 0 and library.asked == []
