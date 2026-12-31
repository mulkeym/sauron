"""Broad questions read every document to the end, and say so when they can't."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent import graph as agent_graph, synthesizer
from src.agent.state import QueryType
from src.agent.strategies import map_reduce
from src.config import settings
from src.generation.llm_client import LLMConnectionError, LLMError, LLMOutputLimitError
from src.retrieval.models import ChunkMetadata, RetrievedChunk
from src.retrieval.query_scope import QueryScope

QUESTION = "compare the uplink of every site"


def passage(doc_id, index, text, page=None):
    return RetrievedChunk(text=text, score=0.5, metadata=ChunkMetadata(
        doc_id=doc_id, filename=f"{doc_id}.pdf", doc_type="pdf", chunk_index=index, start_char=index * 1000,
        page=page, acl_groups=["ALL"], chunk_size_tier="large"))


def document(doc_id, passages, size=1000):
    """Every passage holds one fact that can be recognised later."""
    return [passage(doc_id, i, f"FACT-{doc_id}-{i:03d} ".ljust(size, "x"), page=i + 1) for i in range(passages)]


def facts(text):
    return set(re.findall(r"FACT-\w+-\d{3}", text))


@pytest.fixture
def library(monkeypatch):
    """A document store and a model that notes every fact it is shown."""
    docs = {}
    store = MagicMock()
    store.search.side_effect = lambda **k: [c[0] for c in docs.values()]

    def chunks_of(doc_id, limit=200, tier=None):
        return docs[doc_id] if limit is None else docs[doc_id][:limit]
    store.get_chunks_by_doc.side_effect = chunks_of
    records = MagicMock()
    records.list_documents = AsyncMock(side_effect=lambda groups: [
        SimpleNamespace(doc_id=d, filename=f"{d}.pdf", metadata_tags={"topics": ["uplink"]}) for d in docs])
    records.get_document = AsyncMock(return_value=None)
    lib = SimpleNamespace(docs=docs, store=store, requests=[], refuse=lambda prompt: None)

    def model(system_prompt, user_prompt, **kwargs):
        lib.requests.append(user_prompt)
        error = lib.refuse(user_prompt)
        if error:
            raise error
        return "Notes: " + " ".join(sorted(facts(user_prompt)))
    monkeypatch.setattr(map_reduce, "generate", model)
    monkeypatch.setattr(map_reduce, "embed_query", lambda q: [0.1])
    monkeypatch.setattr("src.agent.strategies.sweep.embed_query", lambda q: [0.1])
    monkeypatch.setattr("src.agent.strategies.sweep._extract_date_filter", lambda *a: None)
    monkeypatch.setattr("src.retrieval.prf.expand_query_with_prf", AsyncMock(return_value=(QUESTION, [0.1])))
    monkeypatch.setattr(map_reduce, "get_feedback_boosts", AsyncMock(return_value={}))
    monkeypatch.setattr("src.api.routes_ingest.get_metadata_store", lambda: records)
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "map_doc_char_budget", 5000)
    return lib


async def read(library):
    return await map_reduce.retrieve_map_reduce(
        {"question": QUESTION, "user_groups": ["ALL"]}, vector_store=library.store)


def notes_text(result):
    """Only the notes. The files' own text comes along with them."""
    return "\n".join(c.text for c in result["retrieved_chunks"] if c.metadata.doc_id == "map-reduce")


@pytest.mark.asyncio
async def test_a_long_document_is_read_to_the_end(library):
    # Longer than one request (5,000 characters) and than the 200 passage default.
    library.docs["guide"] = document("guide", 230)
    result = await read(library)
    assert len(facts(notes_text(result))) == 230
    assert all(len(r) < 6500 for r in library.requests)
    assert result["read_in_full"] == ["guide"]
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_documents_that_were_never_looked_at_are_counted(library):
    """The best matching documents are read. With very many, the rest must be mentioned."""
    library.docs.update({f"d{i}": document(f"d{i}", 1) for i in range(400)})
    result = await read(library)
    looked_at = len({c.metadata.filename for c in result["retrieved_chunks"]})
    assert 0 < looked_at < 400
    assert result["warnings"] == [f"{400 - looked_at} of 400 documents were not looked at, because the others matched "
                                  "the question better. Ask about one dataset or a narrower subject to cover them."]


@pytest.mark.asyncio
async def test_one_very_long_passage_is_split_without_losing_text(library):
    text = "".join(f"FACT-guide-{i:03d} ".ljust(100, "x") for i in range(120))
    library.docs["guide"] = [passage("guide", 0, text)]
    result = await read(library)
    assert len(facts(notes_text(result))) >= 118  # at most a fact that straddles a cut


@pytest.mark.asyncio
async def test_notes_are_kept_per_document_with_its_name(library):
    library.docs.update(north=document("north", 7), south=document("south", 3))
    result = await read(library)
    chunks = {c.metadata.filename: c for c in result["retrieved_chunks"] if c.metadata.doc_id == "map-reduce"}
    assert set(chunks) == {"north.pdf", "south.pdf"}
    assert len(facts(chunks["south.pdf"].text)) == 3 and "south.pdf" in chunks["south.pdf"].text


@pytest.mark.asyncio
async def test_a_section_with_too_much_to_note_is_read_in_smaller_parts(library):
    library.docs["guide"] = document("guide", 12, size=900)
    library.refuse = lambda prompt: LLMOutputLimitError("output limit") if len(facts(prompt)) > 3 else None
    result = await read(library)
    assert len(facts(notes_text(result))) == 12
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_a_partly_read_document_is_used_and_reported(library):
    library.docs["guide"] = document("guide", 12, size=900)
    library.refuse = lambda prompt: LLMError("bad reply") if "FACT-guide-000" in prompt else None
    result = await read(library)
    assert "FACT-guide-011" in notes_text(result)
    assert "FACT-guide-000" not in notes_text(result)
    assert result["read_in_full"] == []
    [warning] = result["warnings"]
    assert "guide.pdf (2 of 3 sections read)" in warning


@pytest.mark.asyncio
async def test_only_the_failed_section_is_read_again(library):
    library.docs["guide"] = document("guide", 12, size=900)
    failures = [LLMConnectionError("dropped")]
    library.refuse = lambda prompt: failures.pop() if "FACT-guide-000" in prompt and failures else None
    result = await read(library)
    assert len(facts(notes_text(result))) == 12
    assert len(library.requests) == 4  # three sections, one of them twice
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_reading_stops_in_time_to_answer_and_says_so(library, monkeypatch):
    library.docs["guide"] = document("guide", 12, size=900)
    monkeypatch.setattr(settings, "async_query_timeout_seconds", 0)
    result = await read(library)
    assert library.requests == []
    assert "guide.pdf" in result["warnings"][0]


@pytest.mark.asyncio
async def test_a_document_with_nothing_stored_is_reported_but_a_spreadsheet_is_not(library):
    library.docs.update(guide=document("guide", 2), lost=document("lost", 1), prices=document("prices", 1))
    library.store.search.side_effect = lambda **k: [passage(d, 0, "summary") for d in library.docs]
    stored = library.store.get_chunks_by_doc.side_effect

    def chunks_of(doc_id, limit=200, tier=None):
        if doc_id == "lost" or (doc_id == "prices" and tier == "large"):
            return []
        return stored(doc_id, limit, tier)
    library.store.get_chunks_by_doc.side_effect = chunks_of
    result = await read(library)
    [warning] = result["warnings"]
    assert "lost.pdf (not read)" in warning and "prices" not in warning
    assert result["read_in_full"] == ["guide"]


@pytest.mark.asyncio
async def test_a_reply_with_notes_and_the_no_data_marker_keeps_its_notes(library, monkeypatch):
    library.docs["guide"] = document("guide", 2)
    monkeypatch.setattr(map_reduce, "generate", lambda **k: "Site A uplink: 10G.\nNO_RELEVANT_DATA for site B.")
    assert "10G" in notes_text(await read(library))
    monkeypatch.setattr(map_reduce, "generate", lambda **k: "NO_RELEVANT_DATA. The document covers printers.")
    result = await read(library)
    assert result["retrieved_chunks"] == [] and result["read_in_full"] == ["guide"]


@pytest.mark.asyncio
async def test_notes_too_long_for_the_answer_are_condensed_until_they_fit(library, monkeypatch):
    for d in "abcdef":
        library.docs[d] = document(d, 4)
    monkeypatch.setattr(settings, "llm_max_context", 10_000)  # notes may use 6,000

    def model(system_prompt, user_prompt, **kwargs):
        if "Combine these" in user_prompt:
            return "Combined: " + " ".join(sorted(facts(user_prompt)))
        return " ".join(sorted(facts(user_prompt))).ljust(2500, ".")
    monkeypatch.setattr(map_reduce, "generate", model)
    result = await read(library)
    assert len(facts(notes_text(result))) == 24
    assert len(notes_text(result)) <= 6000


@pytest.mark.asyncio
async def test_notes_that_cannot_be_condensed_are_cut_with_a_warning(library, monkeypatch):
    for d in "abcdef":
        library.docs[d] = document(d, 4)
    monkeypatch.setattr(settings, "llm_max_context", 10_000)

    def model(system_prompt, user_prompt, **kwargs):
        if "Combine these" in user_prompt:
            raise LLMError("bad reply")
        return "n" * 2500
    monkeypatch.setattr(map_reduce, "generate", model)
    result = await read(library)
    assert 0 < len(notes_text(result)) <= 6000
    assert "too long" in result["warnings"][0]
    assert result["read_in_full"] == []


# --- From notes back to the original passages -----------------------------

def citing_model(wanted, extra=""):
    """Notes only the wanted facts, naming the passage each one came from."""
    def model(system_prompt, user_prompt, **kwargs):
        found = re.findall(r"\[Passage (\d+)\]\n(FACT-\w+-\d{3})", user_prompt)
        return "\n".join(f"- {fact} [Passage {n}]" for n, fact in found if fact in wanted) + extra or "NO_RELEVANT_DATA"
    return model


@pytest.mark.asyncio
async def test_the_passages_behind_the_notes_lead_the_evidence(library, monkeypatch):
    library.docs.update(north=document("north", 60), south=document("south", 60))
    wanted = {"FACT-north-003", "FACT-north-057", "FACT-south-041"}
    monkeypatch.setattr(map_reduce, "generate", citing_model(wanted, extra="\n- a guess [Passage 999]"))
    monkeypatch.setattr(settings, "llm_max_context", 12_000)
    result = await read(library)
    raw = [c for d in library.docs.values() for c in d]
    evidence = synthesizer.build_evidence_pack({
        **result, "question": QUESTION, "retrieved_chunks": result["retrieved_chunks"] + [
            c for c in raw if c not in result["retrieved_chunks"]]})
    originals = [c for c in evidence.citations if c.source_kind == "document"]
    assert {next(iter(facts(c.snippet))) for c in originals[:3]} == wanted
    assert {c.doc_id for c in originals[:2]} == {"north", "south"}  # every document gets its turn
    # Each note points at the original, under the name the model will see for it.
    for fact in wanted:
        [alias] = re.findall(rf"- {fact} \(page {int(fact[-3:]) + 1}\) \[(E\d+)\]", evidence.model_context)
        [cited] = [c for c in evidence.citations if c.evidence_id == evidence.aliases[alias]]
        assert cited.source_kind == "document" and fact in cited.snippet
    assert "[Passage" not in evidence.context and "999" not in evidence.context


@pytest.mark.parametrize("written, used", [
    ("[Passage 3]", [2]), ("[Passages 1, 3]", [0, 2]), ("[Passage 1; Passage 3]", [0, 2]), ("[Passage 1 and 2]", [0, 1]),
    ("[Passage 2-4]", [1, 2, 3]), ("[Passage 2, page 4]", [1]), ("[Passage 99]", []), ("[Passage 1-9999]", [0])])
def test_the_ways_a_model_names_passages(written, used):
    from src.agent.strategies.document_reading import cite_passages
    text, found = cite_passages(f"10G {written}.", ["Ea", "Eb", "Ec", "Ed"])
    assert found == used
    assert text == "10G " + " ".join(f"[{'Ea Eb Ec Ed'.split()[i]}]" for i in used) + "."


def test_notes_give_the_page_of_each_passage_they_name():
    from src.agent.strategies.document_reading import cite_passages
    text, _ = cite_passages("10G [Passage 1]. 5G [Passages 2, 3].", ["Ea", "Eb", "Ec"], ["page 7", "pages 8–9", ""])
    assert text == "10G (page 7) [Ea]. 5G (pages 8–9) [Eb] [Ec]."


@pytest.mark.asyncio
async def test_the_answer_is_given_the_pages_of_what_was_read(library, monkeypatch):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    library.docs["north"] = document("north", 3)
    library.docs["north"][1].metadata.page_end = 3
    monkeypatch.setattr(map_reduce, "generate", lambda system_prompt, user_prompt, **k:
                        "YES" if "[Passage 2]" not in user_prompt else "uplink is 10G [Passage 2]")
    found = await read(library)
    assert "uplink is 10G (pages 2–3) [E" in found["retrieved_chunks"][0].text
    evidence = synthesizer.build_evidence_pack({"question": QUESTION, **found})
    assert "Source: north.pdf (document); pages 2–3" in evidence.model_context
    # What the note names comes first, then the rest of the file.
    assert [(c.page, c.page_end) for c in evidence.citations if c.doc_id == "north"] == [(2, 3), (1, None), (3, None)]


def test_a_note_whose_passage_did_not_fit_names_no_passage(monkeypatch):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    note = notes_chunk("north", 0)
    note.text += " [E0123456789ab]"
    evidence = synthesizer.build_evidence_pack({"question": QUESTION, "retrieved_chunks": [note]})
    assert "notes about north" in evidence.model_context and "0123456789ab" not in evidence.model_context


def test_a_section_cut_in_two_still_names_its_passages():
    from src.agent.strategies.document_reading import halves, sections
    [text] = sections(document("north", 4), 10_000)
    first, second = halves(text)
    assert first.startswith("[Passage 1]") and second.startswith("[Passage 3]")
    [text] = sections([passage("north", 0, "word " * 400)], 10_000)
    assert all(part.startswith("[Passage 1]\n") for part in halves(text))
    assert all(part.startswith("[Passage 1]\n") for part in sections([passage("north", 0, "word " * 400)], 500))


@pytest.mark.parametrize("quote, accepted", [("moves to satellite", True), ("moves to fibre", False), ("my own words", False)])
def test_a_quote_cited_to_notes_is_checked_against_the_document(monkeypatch, quote, accepted):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_max_context", 400)  # room for the notes, not the original
    note = notes_chunk("north", 0)
    note.text = "[north.pdf]:\nmy own words"
    state = {"question": QUESTION, "read_in_full": ["north"], "retrieved_chunks": [
        note, passage("north", 0, "Traffic moves to satellite. " + "x" * 400), passage("other", 0, "It moves to fibre. " + "x" * 400)]}
    evidence = synthesizer.build_evidence_pack(state)
    [notes] = evidence.citations
    result = synthesizer.finalize_answer(state, f'The site "{quote}" [{notes.evidence_id}].', evidence)
    assert (result["response_kind"] == "answer") is accepted


# --- What reaches the final answer ----------------------------------------

def notes_chunk(name, index):
    return RetrievedChunk(text=f"[{name}.pdf]:\nnotes about {name}", score=1.0, metadata=ChunkMetadata(
        doc_id="map-reduce", filename=f"{name}.pdf", doc_type="synthesis", chunk_index=index, start_char=0, acl_groups=["ALL"]))


def pack(monkeypatch, **state):
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    monkeypatch.setattr(settings, "llm_max_context", 20_000)
    chunks = [notes_chunk("north", 0), notes_chunk("south", 1), *document("north", 30), *document("south", 30)]
    return synthesizer.build_evidence_pack({"question": QUESTION, "retrieved_chunks": chunks, "warnings": [], **state})


def was_read(*names):
    from src.agent.state import chunk_key
    return {"files": {n: {"name": f"{n}.pdf", "read": 1, "total": 1, "found": True, "tables": [],
                          "passages": [repr(chunk_key(c)) for c in document(n, 30)]} for n in names}}


def test_original_passages_never_crowd_out_the_notes(monkeypatch):
    evidence = pack(monkeypatch, reading=was_read("north", "south"))
    assert "notes about north" in evidence.context and "notes about south" in evidence.context
    assert evidence.context.index("FACT-north-000") < evidence.context.index("notes about north")  # originals still lead
    assert len(evidence.context) <= 20_000
    # Every passage was read, so nothing is missing; it is only not quoted in full.
    [warning] = evidence.warnings
    assert "summarized what they say" in warning and "incomplete" not in warning


def test_passages_left_out_of_a_file_that_was_not_read_are_still_reported(monkeypatch):
    evidence = pack(monkeypatch, reading=was_read("north"))
    assert any(re.match(r"\d+ of the 30 passages found didn't fit, so this answer may be incomplete", w) for w in evidence.warnings)


def test_a_question_that_mentions_a_diagram_keeps_every_document(monkeypatch):
    figure = passage("drawing", 0, "drawn uplink")
    figure.metadata.content_type, figure.metadata.figure_id = "figure", "p1"
    monkeypatch.setattr(synthesizer, "native_figure_passages",
                        lambda chunks, complete=False: {("drawing", "p1", "drawn uplink"): "drawn uplink"})
    monkeypatch.setattr(synthesizer, "_source_urls", lambda ids: {})
    chunks = [figure, *document("north", 2)]
    question = "explain the uplink of every site with a diagram"

    def context(chunks):
        return synthesizer.build_evidence_pack({"question": question, "retrieved_chunks": chunks}).context
    broad = context([notes_chunk("north", 0), *chunks])
    assert "drawn uplink" in broad and "notes about north" in broad and "FACT-north-001" in broad
    assert "drawn uplink" in context(chunks) and "FACT-north-001" in context(chunks)


# --- Warnings from every step reach the person ----------------------------

@pytest.fixture
def answered(library, monkeypatch):
    """Run the real graph; only the model, search and document records are stand-ins."""
    async def classify(state):
        return {"query_type": state["forced_type"] if "forced_type" in state else QueryType.SWEEP, "sub_tasks": [QUESTION]}
    monkeypatch.setattr(agent_graph, "_classify_node_factory", lambda registry: classify)
    monkeypatch.setattr("src.retrieval.query_scope.resolve_query_scope", AsyncMock(return_value=QueryScope(
        ("guide",), "revision", warnings=("Scope warning.",))))
    monkeypatch.setattr("src.figures.service.image_policy", lambda *a: False)
    monkeypatch.setattr("src.agent.strategies.graph_sources.retrieve_graph_sources", AsyncMock(return_value={}))
    monkeypatch.setattr(agent_graph, "structured_enabled", lambda state: False)
    monkeypatch.setattr("src.knowledge.graph_rag.is_graph_populated", AsyncMock(return_value=True))
    monkeypatch.setattr("src.knowledge.graph_rag.query_graph", AsyncMock(return_value={"context": "", "error": "model refused"}))
    monkeypatch.setattr(synthesizer, "generate", lambda **k: "SAURON_STATUS: answer\nThe uplink is 10G [E1].")

    async def run():
        return await agent_graph.run_agent_streamed(QUESTION, ["ALL"], library.store, None, metadata_store=MagicMock())
    return run


@pytest.mark.asyncio
async def test_warnings_from_every_step_are_shown_with_the_answer(library, answered):
    library.docs["guide"] = document("guide", 12, size=900)
    library.refuse = lambda prompt: LLMError("bad reply") if "FACT-guide-000" in prompt else None
    result = await answered()
    assert "10G" in result.answer
    shown = "\n".join(result.warnings)
    assert "Scope warning." in shown
    assert "guide.pdf (2 of 3 sections read)" in shown
    assert "knowledge graph" in shown.lower()
    assert len(result.warnings) == len(set(result.warnings))


@pytest.mark.asyncio
async def test_only_documents_read_to_the_end_can_be_learned_as_irrelevant(library, monkeypatch):
    """The playground remembers irrelevant documents and skips them for similar questions."""
    import json
    from starlette.requests import Request
    from src.admin import routes

    def visio(name, index, text):
        c = passage(name, index, text)
        c.metadata.filename = f"{name}.vsdx"
        return c

    class Graph:
        async def astream(self, state, stream_mode):
            yield {"retrieve": {"query_type": "sweep", "retrieved_chunks": [notes_chunk("useful", 0)] + [
                visio(d, 0, d) for d in ("useful", "unrelated", "unread")],
                "read_in_full": ["useful", "unrelated"], "relevant_doc_ids": ["useful"], "warnings": ["Unread."]}}
            yield {"enrich": {"warnings": ["No graph."]}}
    learned, shown = AsyncMock(), {}

    def synthesize(state):
        shown.update(state)
        return {"answer": "10G", "citations": [], "warnings": state["warnings"]}
    store = AsyncMock()
    store.resolve_play_user_groups.return_value = ["ALL"]
    pending = []
    monkeypatch.setattr(routes, "get_metadata_store", lambda: store)
    monkeypatch.setattr(routes, "get_vector_store", MagicMock())
    monkeypatch.setattr(routes, "get_schema_registry", MagicMock())
    monkeypatch.setattr(routes.asyncio, "create_task", pending.append)
    monkeypatch.setattr(agent_graph, "create_agent_graph", lambda **k: Graph())
    monkeypatch.setattr(synthesizer, "synthesize_answer", synthesize)
    monkeypatch.setattr("src.agent.profiles.active_snapshot", lambda: {})
    monkeypatch.setattr("src.retrieval.query_cache.judged_cache_lookup", AsyncMock(return_value=SimpleNamespace(
        query_vector=[0.1], cached=None, cache_time=0, judge_time=0, judgment=None, accepted=False, scope_revision="")))
    monkeypatch.setattr("src.figures.service.answer_images", AsyncMock(return_value=[]))
    monkeypatch.setattr("src.audit.activity.record_query_activity", AsyncMock())
    monkeypatch.setattr("src.retrieval.metrics.QueryMetricsCollector.save", AsyncMock())
    monkeypatch.setattr("src.retrieval.strategy_memory.log_strategy_result", AsyncMock())
    monkeypatch.setattr("src.retrieval.feedback.log_feedback", learned)
    response = await routes.playground_start(Request({"type": "http", "headers": []}), question=QUESTION,
                                             play_user="network", mode="full", app_id=0, skip_cache="true")
    [run] = pending
    await run
    job = routes._playground_jobs.pop(json.loads(response.body)["query_id"])
    assert job["step"] == "complete", job
    assert shown["warnings"] == ["Unread.", "No graph."]
    assert learned.await_args.kwargs["relevant_doc_ids"] == ["useful"]
    assert learned.await_args.kwargs["irrelevant_doc_ids"] == ["unrelated"]


def test_following_the_stream_keeps_earlier_warnings():
    from src.agent.state import accumulate
    state = {"warnings": ["first"], "retrieved_chunks": []}
    accumulate(state, {"warnings": ["second", "first"], "reason": "x"})
    accumulate(state, {"reason": "y"})
    assert state["warnings"] == ["first", "second"] and state["reason"] == "y"


# --- Tables stored apart from the passages -------------------------------

@pytest.mark.asyncio
async def test_the_stored_tables_of_a_document_are_read_too(library, tmp_path, monkeypatch):
    from src.agent.state import chunk_key
    from src.db.schema_registry import SchemaRegistry
    from src.ingestion import tabular_ingest
    from src.ingestion.tabular import SheetGrid
    monkeypatch.setattr(settings, "tabular_duckdb_path", str(tmp_path / "tables.duckdb"))
    monkeypatch.setattr(tabular_ingest, "embed_texts", lambda texts: [[0.1] for _ in texts])
    rows = []
    ingest = MagicMock()
    ingest.upsert.side_effect = lambda texts, vectors, metadatas: rows.extend(
        RetrievedChunk(text=t, score=0.0, metadata=m) for t, m in zip(texts, metadatas))
    registry = SchemaRegistry()
    grid = SheetGrid("page3_table1", [["port", "speed"], *[[f"FACT-guide-{900 + i}", "10G"] for i in range(4)]], [3] * 5)
    await tabular_ingest.ingest_grids([grid], "guide", "guide.pdf", "pdf", ["ALL"], "", ingest, AsyncMock(),
                                      schema_registry=registry, generate_fn=lambda **k: '{"table_description": "Ports"}')
    library.docs["guide"] = document("guide", 3)
    passages = library.store.get_chunks_by_doc.side_effect
    library.store.get_chunks_by_doc.side_effect = lambda doc_id, limit=200, tier=None: (
        rows if tier == "table_row" else passages(doc_id, limit, tier))
    monkeypatch.setattr(map_reduce, "generate", lambda **k: "\n".join(
        f"- {fact} [Passage {n}]" for n, fact in re.findall(r"\[Passage (\d+)\][^\[]*?(FACT-guide-90\d)", k["user_prompt"])) or "NO_RELEVANT_DATA")
    result = await map_reduce.retrieve_map_reduce(
        {"question": QUESTION, "user_groups": ["ALL"]}, vector_store=library.store, schema_registry=registry)
    assert "FACT-guide-900" in notes_text(result)
    [table] = [c for c in result["retrieved_chunks"] if c.metadata.chunk_size_tier == "table_row"]
    assert facts(table.original) == {f"FACT-guide-{900 + i}" for i in range(4)}
    assert repr(chunk_key(table)) in result["technical_context_keys"], "the note's source has to be in the evidence"
    assert result["read_in_full"] == ["guide"]
