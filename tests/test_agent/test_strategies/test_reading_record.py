"""What a broad question passes on after reading whole files, and what it says about them."""
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent import graph as agent_graph, synthesizer
from src.agent.state import QueryType
from src.agent.strategies import map_reduce
from src.audit import answers
from src.config import settings
from src.generation.llm_client import LLMError
from src.retrieval.query_scope import QueryScope
from tests.test_agent.test_strategies.test_long_documents import (  # noqa: F401 (library is a fixture)
    QUESTION, citing_model, document, facts, library, notes_chunk, passage,
)


def every(name, passages):
    return {f"FACT-{name}-{i:03d}" for i in range(passages)}


@pytest.fixture
def ask(library, monkeypatch):  # noqa: F811
    """Run the real graph. Returns the prompts of the answer, and the answer itself."""
    lib, prompts = library, {}
    lib.kind, lib.hits, lib.graph = QueryType.SWEEP, [], "GRAPH-OVERVIEW of all sites and their uplinks"

    async def classify(state):
        return {"query_type": lib.kind, "sub_tasks": ["the uplink of the south site"]}
    monkeypatch.setattr(agent_graph, "_classify_node_factory", lambda registry: classify)
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope", AsyncMock(
        side_effect=lambda *a, **k: QueryScope(tuple(lib.docs), "revision")))
    monkeypatch.setattr("src.figures.service.image_policy", lambda *a: False)
    monkeypatch.setattr("src.agent.strategies.graph_sources.retrieve_graph_sources", AsyncMock(return_value={}))
    monkeypatch.setattr(agent_graph, "structured_enabled", lambda state: False)
    monkeypatch.setattr("src.retrieval.stored_tables.add_stored_tables", AsyncMock())
    monkeypatch.setattr("src.knowledge.graph_rag.is_graph_populated", AsyncMock(return_value=True))
    monkeypatch.setattr("src.knowledge.graph_rag.query_graph", AsyncMock(side_effect=lambda *a, **k: {"context": lib.graph}))
    monkeypatch.setattr("src.ingestion.embedder.embed_texts", lambda texts, kind: [[0.1] for _ in texts])
    lib.store.hybrid_search.side_effect = lambda **k: list(lib.hits)

    def write(**kwargs):
        prompts.update(system=kwargs["system_prompt"], user=kwargs["user_prompt"])
        return "SAURON_STATUS: answer\nThe uplink is 10G [E1]."
    monkeypatch.setattr(synthesizer, "generate", write)

    async def run():
        result = await agent_graph.run_agent_streamed(QUESTION, ["ALL"], lib.store, None, metadata_store=MagicMock())
        return prompts, result
    return run


def hit(name, text):
    found = passage(name, 7, text)
    found.metadata.chunk_size_tier = "small"
    return found


# --- 1. Only text that matters is passed on -------------------------------

@pytest.mark.asyncio
async def test_a_file_that_was_read_and_has_nothing_on_the_question_is_left_out(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 4), south=document("south", 40))
    monkeypatch.setattr(map_reduce, "generate", citing_model({"FACT-north-002"}))
    prompts, result = await ask()
    assert facts(prompts["user"]) == every("north", 4), "the file with an answer is there in full, the other one isn't"
    assert result.warnings == []


@pytest.mark.asyncio
async def test_a_passage_that_the_search_found_stays_whatever_the_reading_said(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 4), south=document("south", 40))
    library.hits = [hit("south", "HIT the uplink of the south site is fibre")]
    monkeypatch.setattr(map_reduce, "generate", citing_model({"FACT-north-002"}))
    prompts, _ = await ask()
    assert "HIT the uplink" in prompts["user"] and not facts(prompts["user"]) & every("south", 40)


@pytest.mark.asyncio
async def test_if_the_reading_found_nothing_at_all_the_text_is_still_passed_on(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 4), south=document("south", 4))
    monkeypatch.setattr(map_reduce, "generate", lambda **k: "NO_RELEVANT_DATA")
    prompts, _ = await ask()
    assert facts(prompts["user"]) == every("north", 4) | every("south", 4)
    assert "GRAPH-OVERVIEW" in prompts["user"]


@pytest.mark.asyncio
async def test_the_knowledge_graph_is_left_out_only_if_every_file_was_read(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 4), south=document("south", 12, size=900))
    notes = citing_model({"FACT-north-002"})
    monkeypatch.setattr(map_reduce, "generate", notes)
    prompts, _ = await ask()
    assert "GRAPH-OVERVIEW" not in prompts["user"]

    def fails(**kwargs):
        if "FACT-south-000" in kwargs["user_prompt"]:
            raise LLMError("bad reply")
        return notes(**kwargs)
    monkeypatch.setattr(map_reduce, "generate", fails)
    prompts, result = await ask()
    assert "GRAPH-OVERVIEW" in prompts["user"]
    assert facts(prompts["user"]) >= every("south", 12), "nobody read its first part, so its text has to be there"
    assert result.warnings == ["Not everything was read, so this answer may be incomplete: south.pdf (2 of 3 sections read). "
                               "Ask about this file alone to cover the rest."]


@pytest.mark.asyncio
async def test_text_passed_on_as_a_whole_is_not_ranked(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 30))
    library.hits = [hit("north", "HIT one"), hit("north", "HIT two")]
    library.hits[1].metadata.chunk_index = 8
    monkeypatch.setattr(map_reduce, "generate", citing_model({"FACT-north-002"}))
    await ask()
    [call] = library.store.rerank_chunks.call_args_list
    texts = [c.text[:14].strip() for c in call.args[0] if c.metadata.doc_id == "north"]
    assert sorted(texts) == ["FACT-north-002", "HIT one", "HIT two"]


@pytest.mark.asyncio
async def test_a_stored_table_that_fits_the_question_still_leads_and_comes_once(monkeypatch):
    """Its file may be passed on as a whole. The table must not lose its place in front because of that."""
    from types import SimpleNamespace
    from src.agent.state import chunk_key
    from src.retrieval import stored_tables
    row = passage("north", 3, "port 3 runs at 10G")
    row.metadata.chunk_size_tier = "table_row"
    source = row.model_copy(update={"original": "| port | speed |\n| 3 | 10G |"})
    table = SimpleNamespace(doc_id="north", passages=[row], lines=[1], schema=SimpleNamespace(table="t"), as_source=lambda s, r: source)
    monkeypatch.setattr(stored_tables, "_readable", lambda registry, state: ["t"])
    monkeypatch.setattr(stored_tables, "_matching_rows", AsyncMock(return_value=[row]))
    monkeypatch.setattr(stored_tables, "_tables_of", lambda *a: [table])
    result = {"retrieved_chunks": [*document("north", 2), source.model_copy(update={"whole": True})]}
    await stored_tables.add_stored_tables(result, [QUESTION], {}, None, None)
    [kept] = [c for c in result["retrieved_chunks"] if c.original]
    assert not kept.whole and repr(chunk_key(kept)) in result["technical_context_keys"]


@pytest.mark.asyncio
async def test_files_nobody_looked_at_come_after_those_with_an_answer(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 12))
    from src.agent.strategies import sweep
    found = document("other", 40)
    for c in found:
        c.score = 5.0
    monkeypatch.setattr(agent_graph, "retrieve_sweep", AsyncMock(return_value={"retrieved_chunks": found}))
    monkeypatch.setattr(map_reduce, "generate", citing_model({"FACT-north-002"}))
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope", AsyncMock(
        return_value=QueryScope(("north", "other"), "revision")))
    monkeypatch.setattr(settings, "llm_max_context", 16_000)
    prompts, result = await ask()
    assert facts(prompts["user"]) >= every("north", 12)
    [notice] = result.warnings
    assert re.match(r"\d+ of the 40 passages found didn't fit, so this answer may be incomplete", notice)


# --- 2. The model is told what was read -----------------------------------

@pytest.mark.asyncio
async def test_the_model_gets_a_line_for_every_file(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 4), south=document("south", 4), east=document("east", 12, size=900))
    notes = citing_model({"FACT-north-002"})

    def model(**kwargs):
        if "FACT-east-000" in kwargs["user_prompt"]:
            raise LLMError("bad reply")
        return notes(**kwargs)
    monkeypatch.setattr(map_reduce, "generate", model)
    prompts, _ = await ask()
    record, _, evidence = prompts["user"].partition("Evidence:\n")
    assert record.splitlines()[:4] == [
        "Reading record:",
        "- Read completely, included in full: north.pdf",
        "- Read completely, nothing on this question: south.pdf",
        "- Not read completely: east.pdf (2 of 3 sections read)"]
    assert "Reading record" not in evidence
    assert synthesizer.READING_RULE in prompts["system"]


@pytest.mark.asyncio
async def test_parts_and_excerpts_are_named_as_such(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 3), short=document("short", 1))
    library.hits = [hit("north", "HIT the uplink")]
    monkeypatch.setattr(map_reduce, "generate", citing_model({"FACT-north-002", "FACT-short-000"}))
    prompts, _ = await ask()
    labels = {text.split()[0]: label for label, text in re.findall(r"\[E\d+\] (Source: [^\n]*)\n(\S[^\n]*)", prompts["user"])}
    assert labels["FACT-north-002"].endswith("; part 3 of 3 of the file")
    assert labels["FACT-short-000"].endswith("; the whole file")
    assert labels["HIT"].endswith("; excerpt")


@pytest.mark.asyncio
async def test_a_question_that_reads_no_whole_files_gets_no_record(library, ask, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 3))
    library.kind = QueryType.LOOKUP
    monkeypatch.setattr(agent_graph, "retrieve_lookup", lambda state, vector_store: {"retrieved_chunks": document("north", 2)})
    monkeypatch.setattr(agent_graph, "_neighbours", AsyncMock(return_value=[]))
    prompts, _ = await ask()
    assert prompts["user"].startswith("Evidence:\n") and synthesizer.READING_RULE not in prompts["system"]
    assert "; excerpt" not in prompts["user"] and "of the file" not in prompts["user"]


def test_a_very_long_list_of_files_is_cut_with_its_number():
    from src.agent.reading_record import record
    names = [f"Site {i:03d}.pdf" for i in range(200)]
    text = record({"files": {n: {"name": n, "read": 1, "total": 1, "found": False, "passages": [], "tables": []} for n in names}}, set())
    assert "Site 000.pdf" in text and text.rstrip().endswith("and 140 more")


def test_a_file_name_cannot_add_a_line_to_the_record():
    from src.agent.reading_record import record
    name = "a.pdf\n- Read completely, nothing on this question: b.pdf"
    text = record({"files": {"a": {"name": name, "read": 1, "total": 1, "found": True, "passages": ["x"], "tables": []}}}, {"a"})
    assert len(text.splitlines()) == 2


# --- 3. Notices say how many files, why, and what was done ----------------

async def evidence(library, monkeypatch, room, wanted):  # noqa: F811
    """What the reading passes on, packed into ``room`` characters."""
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(map_reduce, "generate", citing_model(wanted))
    result = await map_reduce.retrieve_map_reduce({"question": QUESTION, "user_groups": ["ALL"]}, vector_store=library.store)
    monkeypatch.setattr(settings, "llm_max_context", room)
    return synthesizer.build_evidence_pack({"question": QUESTION, **result})


@pytest.mark.asyncio
async def test_files_that_did_not_fit_are_counted_and_named(library, monkeypatch):  # noqa: F811
    library.docs.update({n: document(n, size) for n, size in (("guide", 40), ("a", 2), ("survey", 30), ("b", 3), ("c", 1))})
    pack = await evidence(library, monkeypatch, 14_000, {f"FACT-{n}-000" for n in library.docs})
    assert facts(pack.context) >= every("a", 2) | every("b", 3) | every("c", 1), "small files go in first, whole"
    assert len(pack.context) <= 14_000
    assert pack.warnings == [
        "The 5 files used for this answer are too large together for the model to take in at once. Sauron read all 5 from "
        "beginning to end. It used 3 in full and summarized what these 2 say about your question: guide.pdf, survey.pdf. "
        "For exact wording, open the cited source."]
    assert "- Read completely, too long to include, see the notes: guide.pdf; survey.pdf" in pack.reading


@pytest.mark.asyncio
async def test_one_file_that_did_not_fit(library, monkeypatch):  # noqa: F811
    library.docs.update(guide=document("guide", 40), a=document("a", 2))
    pack = await evidence(library, monkeypatch, 9_000, {"FACT-guide-000", "FACT-a-000"})
    assert pack.warnings == [
        "The 2 files used for this answer are too large together for the model to take in at once. Sauron read both from "
        "beginning to end. It used 1 in full and summarized what this one says about your question: guide.pdf. "
        "For exact wording, open the cited source."]


@pytest.mark.asyncio
async def test_the_only_file_did_not_fit(library, monkeypatch):  # noqa: F811
    library.docs.update(guide=document("guide", 40), other=document("other", 3))
    pack = await evidence(library, monkeypatch, 9_000, {"FACT-guide-000"})
    assert pack.warnings == [
        "guide.pdf is too large for the model to take in at once. Sauron read it from beginning to end and summarized "
        "what it says about your question. For exact wording, open the cited source."]


@pytest.mark.asyncio
async def test_no_file_fits_in_full_and_many_names_are_cut(library, monkeypatch):  # noqa: F811
    library.docs.update({f"site{i:02d}": document(f"site{i:02d}", 5) for i in range(12)})
    pack = await evidence(library, monkeypatch, 4_900, {f"FACT-site{i:02d}-000" for i in range(12)})
    [notice] = pack.warnings
    assert notice.startswith("The 12 files used for this answer are too large together for the model to take in at once. Sauron read "
                             "all 12 from beginning to end and summarized what they say about your question: site00.pdf, ")
    assert "site09.pdf and 2 more. For exact wording" in notice and "site10" not in notice


@pytest.mark.asyncio
async def test_files_that_fit_need_no_notice(library, monkeypatch):  # noqa: F811
    library.docs.update(north=document("north", 5), south=document("south", 5))
    pack = await evidence(library, monkeypatch, 20_000, {"FACT-north-000", "FACT-south-000"})
    assert pack.warnings == [] and facts(pack.context) == every("north", 5) | every("south", 5)


@pytest.mark.asyncio
async def test_a_file_read_in_part_is_not_counted_as_read(library, monkeypatch):  # noqa: F811
    library.docs.update(guide=document("guide", 40), a=document("a", 2))
    notes = citing_model({"FACT-guide-010", "FACT-a-000"})
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})

    def model(**kwargs):
        if "FACT-guide-000" in kwargs["user_prompt"]:
            raise LLMError("bad reply")
        return notes(**kwargs)
    monkeypatch.setattr(map_reduce, "generate", model)
    result = await map_reduce.retrieve_map_reduce({"question": QUESTION, "user_groups": ["ALL"]}, vector_store=library.store)
    monkeypatch.setattr(settings, "llm_max_context", 9_000)
    pack = synthesizer.build_evidence_pack({"question": QUESTION, **result})
    [unread] = pack.warnings
    assert unread.startswith("Not everything was read, so this answer may be incomplete: guide.pdf (")
    assert "beginning to end" not in " ".join(pack.warnings)


@pytest.mark.asyncio
async def test_summaries_that_were_shortened_again_are_mentioned(library, monkeypatch):  # noqa: F811
    for d in "abcdef":
        library.docs[d] = document(d, 4)
    monkeypatch.setattr(settings, "llm_max_context", 10_000)

    def model(system_prompt, user_prompt, **kwargs):
        if "Combine these" in user_prompt:
            return "Combined: " + " ".join(sorted(facts(user_prompt)))
        return " ".join(sorted(facts(user_prompt))).ljust(2500, ".")
    monkeypatch.setattr(map_reduce, "generate", model)
    result = await map_reduce.retrieve_map_reduce({"question": QUESTION, "user_groups": ["ALL"]}, vector_store=library.store)
    assert result["warnings"] == ["The summaries of 6 files were still too large, so Sauron shortened them once more. Small details "
                                  "may be missing. A narrower question gives more detail."]


@pytest.mark.asyncio
async def test_files_set_aside_after_a_look_at_their_summary_are_counted(library, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    library.docs.update(north=document("north", 3), south=document("south", 40), east=document("east", 40))
    from src.api import routes_ingest
    routes_ingest.get_metadata_store().list_documents = AsyncMock(side_effect=lambda groups: [SimpleNamespace(
        doc_id=d, filename=f"{d}.pdf", metadata_tags={"summary": f"About the {d} site"}) for d in library.docs])
    notes = citing_model({"FACT-north-001"})
    monkeypatch.setattr(map_reduce, "generate", lambda **k: notes(**k) if "You decide" not in k["system_prompt"]
                        else "YES" if "north" in k["user_prompt"] else "NO")
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    result = await map_reduce.retrieve_map_reduce({"question": QUESTION, "user_groups": ["ALL"]}, vector_store=library.store)
    monkeypatch.setattr(settings, "llm_max_context", 9_000)
    pack = synthesizer.build_evidence_pack({"question": QUESTION, **result})
    assert pack.warnings == ["2 of 3 files were not read, because their summaries don't fit the question: east.pdf, south.pdf. "
                             "Ask about one of them directly if it should be included."]
    assert "- Not read, because the summary does not fit the question: east.pdf; south.pdf" in pack.reading
    # Their text is passed on where there is room for it. Nothing was skipped then.
    raw = [c.model_copy(update={"whole": True}) for d in ("south", "east") for c in library.docs[d]]
    monkeypatch.setattr(settings, "llm_max_context", 200_000)
    pack = synthesizer.build_evidence_pack({"question": QUESTION, **result, "retrieved_chunks": result["retrieved_chunks"] + raw})
    assert pack.warnings == [] and "- Included in full: east.pdf; south.pdf" in pack.reading


def test_passages_of_a_normal_question_that_did_not_fit_are_counted(monkeypatch):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_max_context", 5_000)
    pack = synthesizer.build_evidence_pack({"question": QUESTION, "retrieved_chunks": document("north", 9)})
    used = len(pack.citations)
    assert pack.warnings == [f"{9 - used} of the 9 passages found didn't fit, so this answer may be incomplete. "
                             "A narrower question leaves more room."]


def test_an_overview_that_did_not_fit_is_not_taken_for_text_of_a_file(monkeypatch):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_max_context", 5_000)
    overview = passage("knowledge-graph", 0, "GRAPH " * 2000)
    pack = synthesizer.build_evidence_pack({"question": QUESTION, "retrieved_chunks": [overview, *document("north", 2)]})
    assert len(pack.citations) == 2
    assert pack.warnings == ["The overview from the knowledge graph was too long to include. Sauron makes it from your files; "
                             "the passages found in the files themselves are not affected."]


def test_a_helper_text_that_did_not_fit_is_not_called_the_knowledge_graph(monkeypatch):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_max_context", 5_000)
    helper = passage("metadata-context", 0, "META " * 2000)
    pack = synthesizer.build_evidence_pack({"question": QUESTION, "retrieved_chunks": [helper, *document("north", 2)]})
    assert pack.warnings == ["Supplemental generated context was limited to prioritize original source passages."]


@pytest.mark.asyncio
async def test_the_record_counts_towards_the_size_of_the_evidence(library, monkeypatch):  # noqa: F811
    library.docs.update({f"site_with_a_long_name_{i:02d}": document(f"site_with_a_long_name_{i:02d}", 3, size=120) for i in range(30)})
    pack = await evidence(library, monkeypatch, 12_000, {f"FACT-site_with_a_long_name_{i:02d}-000" for i in range(30)})
    assert len(pack.reading) > 700 and len(pack.reading) + len(pack.context) <= 12_000


@pytest.mark.parametrize("notice, reason", [
    ("Not everything was read, so this answer may be incomplete: a.pdf (3 of 5 sections read). Ask about this file alone to cover the rest.",
     "documents_unread"),
    ("The 8 files used for this answer are too large together for the model to take in at once. Sauron read all 8.", ""),
    ("The summaries of 40 files were still too large, so Sauron shortened them once more.", ""),
    ("The overview from the knowledge graph was too long to include.", ""),
])
def test_only_unread_files_count_as_gaps(notice, reason):
    assert answers.gap(notice) == reason
