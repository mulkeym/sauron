from __future__ import annotations
"""Ingestion job queue with step-level status tracking."""
import asyncio
import logging
import time
import threading
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from src.config import settings

logger = logging.getLogger(__name__)


class IngestStep(StrEnum):
    QUEUED = "queued"
    PARSING = "parsing"
    CATEGORIZING = "categorizing"
    EXTRACTING_METADATA = "extracting_metadata"
    CHUNKING = "chunking"
    EMBEDDING = "embedding"
    STORING = "storing"
    EXTRACTING_ENTITIES = "extracting_entities"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass
class IngestJob:
    job_id: str
    filename: str
    file_path: str
    acl_groups: list[str]
    uploaded_by: str
    category: str = ""
    dataset_id: int = 0
    inherited_groups: list[str] | None = None  # what its dataset's groups were; None if it has its own
    source_url: str = ""
    metadata_tags: dict = field(default_factory=dict)
    auto_categorize: bool = True
    build_graph: bool = True
    graph_only: bool = False
    read_again: bool = False  # replaces the content of the document doc_id
    staged_id: str = ""  # where its new content is until it is complete
    step: IngestStep = IngestStep.QUEUED
    progress: str = ""
    doc_id: str = ""
    chunk_count: int = 0
    entity_count: int = 0
    relationship_count: int = 0
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    completed_at: float = 0.0


class IngestQueue:
    def __init__(self):
        self._jobs: dict[str, IngestJob] = {}
        self._queue: asyncio.Queue | None = None
        self._worker_running = False
        self._workers: list[asyncio.Task] = []
        self._graph_rebuild_lock = asyncio.Lock()

    def enqueue(self, filename: str, file_path: str, acl_groups: list[str],
                uploaded_by: str, category: str = "", dataset_id: int = 0,
                source_url: str = "",
                auto_categorize: bool = True, build_graph: bool = True,
                inherited_groups: list[str] | None = None) -> str:
        job_id = str(uuid.uuid4())[:8]
        job = IngestJob(
            job_id=job_id, filename=filename, file_path=file_path,
            acl_groups=acl_groups, uploaded_by=uploaded_by,
            category=category, dataset_id=dataset_id, source_url=source_url,
            auto_categorize=auto_categorize, build_graph=build_graph, inherited_groups=inherited_groups,
        )
        self._jobs[job_id] = job
        if self._queue:
            self._queue.put_nowait(job_id)
        return job_id

    def enqueue_graph_rebuild(self, doc) -> str:
        """Rebuild one existing document without uploading, parsing, or reindexing it."""
        terminal = (IngestStep.COMPLETE, IngestStep.FAILED)
        for job in self._jobs.values():
            if job.graph_only and job.doc_id == doc.doc_id and job.step not in terminal:
                return job.job_id
        job_id = str(uuid.uuid4())[:8]
        job = IngestJob(
            job_id=job_id, filename=doc.filename, file_path="",
            acl_groups=list(doc.acl_groups), uploaded_by="admin", doc_id=doc.doc_id,
            dataset_id=doc.dataset_id, graph_only=True, chunk_count=doc.chunk_count,
        )
        self._jobs[job_id] = job
        if self._queue:
            self._queue.put_nowait(job_id)
        return job_id

    def enqueue_read_again(self, doc) -> str:
        """Read a document's kept original again. It stays the same document, with new content."""
        terminal = (IngestStep.COMPLETE, IngestStep.FAILED)
        for job in self._jobs.values():
            if job.read_again and job.doc_id == doc.doc_id and job.step not in terminal:
                return job.job_id
        job_id = str(uuid.uuid4())[:8]
        self._jobs[job_id] = IngestJob(
            job_id=job_id, filename=doc.filename, file_path="", acl_groups=list(doc.acl_groups or []),
            uploaded_by="admin", category=doc.category or "", dataset_id=doc.dataset_id, doc_id=doc.doc_id,
            auto_categorize=False, read_again=True, progress="Waiting to be read again",
        )
        if self._queue:
            self._queue.put_nowait(job_id)
        return job_id

    def get_job(self, job_id: str) -> IngestJob | None:
        return self._jobs.get(job_id)

    def list_jobs(self) -> list[IngestJob]:
        return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def has_active_jobs(self) -> bool:
        """True if any job is queued or mid-processing (not in a terminal state).

        Used to block destructive operations (e.g. purging the knowledge graph)
        while an in-flight ingestion could still be writing to it.
        """
        terminal = (IngestStep.COMPLETE, IngestStep.FAILED)
        return any(job.step not in terminal for job in self._jobs.values())

    def update_step(self, job_id: str, step: IngestStep, progress: str = ""):
        job = self._jobs.get(job_id)
        if job:
            job.step = step
            job.progress = progress

    def complete_job(self, job_id: str, doc_id: str, chunk_count: int, entity_count: int = 0, relationship_count: int = 0):
        job = self._jobs.get(job_id)
        if job:
            job.step = IngestStep.COMPLETE
            job.doc_id = doc_id
            job.chunk_count = chunk_count
            job.entity_count = entity_count
            job.relationship_count = relationship_count
            job.completed_at = time.time()

    def fail_job(self, job_id: str, error: str):
        job = self._jobs.get(job_id)
        if job:
            job.step = IngestStep.FAILED
            job.error = error
            job.completed_at = time.time()

    max_parallel: int = 3  # max concurrent ingestion jobs

    async def start_worker(self, vector_store, metadata_store):
        """Start the background worker that processes the queue."""
        if self._worker_running:
            return
        self._queue = asyncio.Queue()
        self._worker_running = True

        # Re-queue any jobs that were queued before worker started
        for job in self._jobs.values():
            if job.step == IngestStep.QUEUED:
                self._queue.put_nowait(job.job_id)

        # Start multiple worker tasks for parallel processing
        from src.config import settings
        self.max_parallel = settings.max_parallel_ingestion
        for i in range(self.max_parallel):
            self._workers.append(asyncio.create_task(self._worker_loop(vector_store, metadata_store)))

    async def stop_worker(self):
        """Cancel indexing tasks and reap any active extraction subprocess."""
        for task in self._workers:
            task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._worker_running = False

    async def _worker_loop(self, vector_store, metadata_store):
        import traceback
        while True:
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            if not job:
                self._queue.task_done()
                continue
            try:
                await self._process_job(job, vector_store, metadata_store)
            except asyncio.CancelledError:
                self.fail_job(job_id, "Ingestion interrupted by application shutdown")
                await self._cleanup_failed_job(job, vector_store, metadata_store)
                raise
            except Exception as e:
                error_msg = f"{str(e)}\n{traceback.format_exc()}"
                logger.error(f"Ingestion failed for {job.filename} at step {job.step}: {error_msg}")
                self.fail_job(job_id, self._read_again_error(e) if job.read_again else error_msg)
                # Roll back partial writes so a failed job can't orphan chunks.
                # Ingestion writes vectors before committing metadata, so a
                # mid-flight failure would otherwise leave LanceDB chunks with
                # no owning document. Deleting by this job's doc_id is bounded
                # to exactly this job (a no-op if nothing was written yet).
                await self._cleanup_failed_job(job, vector_store, metadata_store)
            finally:
                self._queue.task_done()
                # Worker failures must not leak uploaded source files.
                if job.file_path and job.step in (IngestStep.COMPLETE, IngestStep.FAILED):
                    try:
                        Path(job.file_path).unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("Could not remove upload %s: %s", job.filename, exc)

    @staticmethod
    def _read_again_error(error) -> str:
        from src.datasets.service import DocumentDeleted, PartlyReplaced
        if isinstance(error, DocumentDeleted):
            return str(error)
        if isinstance(error, PartlyReplaced):
            return f"Only part of its content was replaced. Read it again to complete this. {error}"
        return f"It could not be read again, so its earlier version stays in use. {error}"

    async def _cleanup_failed_job(self, job: IngestJob, vector_store, metadata_store):
        """Remove any partial writes left by a failed job, keyed on its doc_id.

        Bounded to the failed job's own doc_id, so it is safe even if the rest
        of the store is healthy. Both deletes are no-ops when nothing was
        written for the doc_id yet (e.g. early failures). A document that is
        read again keeps what it had: only its unfinished new content goes.
        """
        doc_id = job.staged_id if job.read_again else job.doc_id
        if job.graph_only or not doc_id:
            return
        try:
            vector_store.delete_by_doc_id(doc_id)
        except Exception as ce:
            logger.warning(f"Partial-chunk cleanup failed for {job.filename} ({doc_id}): {ce}")
        try:
            await metadata_store.delete_document(doc_id)
        except Exception as ce:
            logger.warning(f"Partial-metadata cleanup failed for {job.filename} ({doc_id}): {ce}")
        try:
            from src.ingestion.tabular_ingest import cleanup_spreadsheet_tables
            await cleanup_spreadsheet_tables(doc_id, metadata_store)
        except Exception as ce:
            logger.warning(f"Partial-tabular cleanup failed for {job.filename} ({doc_id}): {ce}")

    async def _build_knowledge_graph(self, job: IngestJob, kg_text: str, doc_id: str):
        """Build optional graph data without rolling back searchable passages."""
        if not kg_text.strip():
            warning = "Knowledge graph skipped: no extracted text to analyze"
            job.warnings.append(warning)
            self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES, warning)
            return
        self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES, "Building knowledge graph...")
        from src.knowledge.graph_rag import (
            insert_document as lightrag_insert,
            get_graph_counts,
            estimate_kg_timeout_seconds,
        )
        from src.config import settings as _kg_settings

        MAX_RETRIES = max(1, int(_kg_settings.kg_extract_max_retries))
        TIMEOUT_SECS = estimate_kg_timeout_seconds(kg_text)
        import logging as _log
        _kg_logger = _log.getLogger(__name__)
        _kg_logger.info(
            f"KG extract budget for {job.filename}: {TIMEOUT_SECS}s, "
            f"retries={MAX_RETRIES}, text_chars={len(kg_text)}"
        )
        self.update_step(
            job.job_id, IngestStep.EXTRACTING_ENTITIES,
            f"Building knowledge graph (budget {TIMEOUT_SECS // 60}m, "
            f"{len(kg_text):,} chars)…",
        )

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                nodes_before, edges_before = await get_graph_counts()

                if attempt > 1:
                    # Later attempts get a longer leash — cancel+retry is costly
                    TIMEOUT_SECS = min(
                        int(TIMEOUT_SECS * 1.5),
                        int(_kg_settings.kg_extract_timeout_max_seconds),
                    )
                    self.update_step(
                        job.job_id, IngestStep.EXTRACTING_ENTITIES,
                        f"Knowledge graph retry {attempt}/{MAX_RETRIES} "
                        f"(budget {TIMEOUT_SECS // 60}m)…",
                    )

                await asyncio.wait_for(
                    lightrag_insert(
                        kg_text,
                        doc_id=doc_id,
                        filename=job.filename,
                        **({"rebuild": True} if job.graph_only or job.read_again else {}),
                    ),
                    timeout=TIMEOUT_SECS,
                )

                nodes_after, edges_after = await get_graph_counts()
                job.entity_count = max(0, nodes_after - nodes_before)
                job.relationship_count = max(0, edges_after - edges_before)

                if job.graph_only:
                    from src.knowledge.graph_rag import get_document_graph_counts
                    job.entity_count, job.relationship_count = await get_document_graph_counts(doc_id)
                    message = (f"Knowledge graph rebuilt ({job.entity_count} entities, "
                               f"{job.relationship_count} relationships for this document)")
                    if job.entity_count == 0 and job.relationship_count == 0:
                        message = "Graph rebuild finished with no entities or relationships for this document; inspect the stored passages and model output."
                        job.warnings.append(message)
                        _kg_logger.warning(message)
                elif nodes_after == 0 and edges_after == 0:
                    message = (
                        "Knowledge graph extraction finished, but the graph is empty. "
                        "Check extracted text and model output format; no entities or relationships were stored."
                    )
                    job.warnings.append(message)
                    _kg_logger.warning(message)
                else:
                    message = (
                        f"Knowledge graph complete ({job.entity_count} new entities, "
                        f"{job.relationship_count} new relationships)"
                    )
                self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES, message)
                return True  # success
            except asyncio.TimeoutError:
                _kg_logger.warning(
                    f"KG extraction timed out for {job.filename} "
                    f"(attempt {attempt}/{MAX_RETRIES}, budget {TIMEOUT_SECS}s)"
                )
                # Cancelled ainsert can leave LightRAG pipeline busy=True,
                # which makes later inserts return early with 0 entities.
                try:
                    from src.knowledge.graph_rag import release_pipeline_busy
                    await release_pipeline_busy()
                except Exception as rel_err:
                    _kg_logger.warning(f"Pipeline release after timeout failed: {rel_err}")
                if attempt == MAX_RETRIES:
                    # Partial graph may still exist from in-progress extract
                    partial = "partial counts unavailable"
                    try:
                        nodes_after, edges_after = await get_graph_counts()
                        job.entity_count = max(0, nodes_after - nodes_before)
                        job.relationship_count = max(0, edges_after - edges_before)
                        partial = f"partial: {job.entity_count} entities / {job.relationship_count} rels"
                    except Exception as count_error:
                        _kg_logger.warning(f"Could not read partial graph counts: {count_error}")
                    message = f"Knowledge graph timed out after {MAX_RETRIES} attempt(s) ({partial})"
                    job.warnings.append(message)
                    self.update_step(
                        job.job_id, IngestStep.EXTRACTING_ENTITIES,
                        message,
                    )
            except Exception as e:
                _kg_logger.warning(f"KG extraction failed for {job.filename} (attempt {attempt}/{MAX_RETRIES}): {e}")
                try:
                    from src.knowledge.graph_rag import release_pipeline_busy
                    await release_pipeline_busy()
                except Exception:
                    pass
                if attempt == MAX_RETRIES:
                    from src.knowledge.resilient_lightrag import PartialGraphError
                    if isinstance(e, PartialGraphError):
                        try:
                            from src.knowledge.graph_rag import get_document_graph_counts
                            job.entity_count, job.relationship_count = await get_document_graph_counts(doc_id)
                        except Exception:
                            pass  # The extraction failure remains the primary diagnostic.
                        message = str(e)[:500]
                    else:
                        message = f"Knowledge graph failed: {str(e)[:300]}"
                    job.warnings.append(message)
                    self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES,
                        message)

        return False

    async def _rebuild_graph_job(self, job, vector_store, metadata_store):
        from src.knowledge.rebuild import read_indexed_graph_text
        from src.knowledge.kg_format import should_skip_graph

        doc = await metadata_store.get_document(job.doc_id)
        if doc is None:
            raise RuntimeError("Document no longer exists; graph rebuild skipped")
        if should_skip_graph(doc.filename):
            self.complete_job(job.job_id, job.doc_id, doc.chunk_count)
            job.progress = "Skipped: structured data is not processed by the knowledge graph"
            return
        self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES, "Reading stored passages for graph rebuild…")
        text = await asyncio.to_thread(read_indexed_graph_text, vector_store, doc.doc_id)
        if not text:
            raise RuntimeError("No stored passages are available; re-ingest this document to recover its graph")
        if await self._build_knowledge_graph(job, text, doc.doc_id):
            self.complete_job(job.job_id, doc.doc_id, doc.chunk_count,
                              job.entity_count, job.relationship_count)
        else:
            self.fail_job(job.job_id, job.warnings[-1] if job.warnings else "Knowledge graph rebuild failed")

    async def _open_original(self, job, metadata_store):
        """The document that is read again. Its kept original becomes the file of the job."""
        import tempfile
        from src.datasets.service import DocumentDeleted
        from src.sources.storage import OriginalStore
        doc = await metadata_store.get_document(job.doc_id)
        if doc is None:
            raise DocumentDeleted("The document was deleted before it was read again.")
        job.acl_groups, job.category, job.dataset_id = list(doc.acl_groups or []), doc.category or "", doc.dataset_id
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(doc.filename).suffix) as file:
            job.file_path = file.name
        try:
            await asyncio.to_thread(OriginalStore().copy, doc.doc_id, doc.content_hash, job.file_path)
        except (OSError, TypeError, ValueError) as error:
            logger.warning("The original of %s could not be opened: %s", doc.doc_id, error)
            raise RuntimeError("Its original file is missing or damaged.") from error
        return doc

    async def _is_in_graph(self, job) -> bool:
        from src.knowledge.graph_rag import get_document_graph_counts
        try:
            return any(await get_document_graph_counts(job.doc_id))
        except Exception as error:
            logger.warning("The graph of %s could not be read: %s", job.doc_id, error)
            job.warnings.append("The knowledge graph could not be opened, so it still has the earlier text of this document.")
            return False

    async def _process_job(self, job: IngestJob, vector_store, metadata_store):
        if job.graph_only:
            # Waiting rebuilds must not consume their model-processing timeout.
            async with self._graph_rebuild_lock:
                return await self._rebuild_graph_job(job, vector_store, metadata_store)
        import asyncio
        from src.ingestion.isolation import extract_in_worker
        from src.ingestion.prepared_index import index_prepared
        from src.ingestion.chunker import chunk_text
        from src.ingestion.page_numbers import PAGED_TYPES, document_passages
        from src.ingestion.embedder import embed_texts
        from src.ingestion.tabular_ingest import SPREADSHEET_DOC_TYPES
        from src.ingestion.tabular_chunker import build_tier_chunks
        from src.knowledge.categorizer import categorize_document
        from src.retrieval.models import ChunkMetadata

        earlier = await self._open_original(job, metadata_store) if job.read_again else None
        doc_id = str(uuid.uuid4())
        file_path = Path(job.file_path)

        # Duplicate check: hash file content before doing any work
        import hashlib
        def hash_file():
            with file_path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
        content_hash = await asyncio.to_thread(hash_file)

        # Check by content hash
        existing = None if earlier else await metadata_store.find_by_content_hash(content_hash)
        if existing:
            self.fail_job(job.job_id, f"Duplicate: identical content already ingested as '{existing.filename}' (doc_id: {existing.doc_id[:8]}...). "
                                      'To have Sauron read that file once more, choose "Read again" for it on the Documents page.')
            try:
                file_path.unlink(missing_ok=True)
            except Exception:
                pass
            return

        # A changed source may retain its filename; edition selection handles coexistence.

        # Step 1: All file parsing runs outside the API process.
        self.update_step(job.job_id, IngestStep.PARSING, f"Parsing {job.filename}")
        prepared = await extract_in_worker(
            file_path, job.filename,
            progress_cb=lambda message: self.update_step(job.job_id, IngestStep.PARSING, message),
        )
        try:
            parsed = prepared.parsed
            if earlier:
                from src.ingestion.figure_extract import keep_descriptions, undescribed_note
                figures = prepared.pdf.figure_records if prepared.pdf else prepared.office.figures if prepared.office else []
                before = undescribed_note(figures)
                keep_descriptions(figures, await metadata_store.list_figures([job.doc_id]))
                prepared.warnings = [w for w in prepared.warnings if w != before] + [n for n in [undescribed_note(figures)] if n]
            job.warnings = list(prepared.warnings)

            # Step 2: Categorize (LLM call — run in thread)
            category = job.category
            if not category and job.auto_categorize:
                self.update_step(job.job_id, IngestStep.CATEGORIZING, "Auto-categorizing with LLM")
                cat_result = await asyncio.to_thread(
                    categorize_document,
                    filename=parsed.filename, doc_type=parsed.doc_type,
                    text_preview=parsed.text[:500], metadata_store=metadata_store,
                )
                if cat_result.is_new:
                    await metadata_store.add_proposal(
                        proposed_name=cat_result.category, proposed_description=cat_result.description,
                        proposed_acl_groups=cat_result.suggested_acl_groups,
                        proposed_keywords=cat_result.suggested_keywords,
                        proposed_grs=cat_result.suggested_grs, proposed_by="auto-categorizer",
                    )
                    category = "uncategorized"
                else:
                    category = cat_result.category
                job.category = category  # update job so queue UI shows it

            # Inherit default ACL from category if none provided
            if not job.acl_groups and category and category != "uncategorized":
                cat_record = await metadata_store.get_category(category)
                if cat_record and cat_record.acl_groups:
                    job.acl_groups = cat_record.acl_groups

            # Extract structured metadata (includes summary)
            self.update_step(job.job_id, IngestStep.EXTRACTING_METADATA, "Extracting document metadata...")
            from src.ingestion.metadata_extractor import extract_metadata
            metadata = await asyncio.to_thread(extract_metadata, parsed.text, parsed.filename)
            doc_summary = metadata.get("summary", "")
            job.metadata_tags = metadata
            if earlier and not doc_summary:
                # The model gave no answer. What it wrote before is about the same file.
                doc_summary, job.metadata_tags = earlier.summary or "", dict(earlier.metadata_tags or {})

            # Log extraction results
            field_counts = {k: len(v) for k, v in metadata.items() if isinstance(v, list) and v}
            if field_counts:
                counts_str = ", ".join(f"{v} {k}" for k, v in field_counts.items())
                self.update_step(job.job_id, IngestStep.EXTRACTING_METADATA, f"Extracted: {counts_str}")
            else:
                self.update_step(job.job_id, IngestStep.EXTRACTING_METADATA, "No metadata extracted")

            # Step 3-5: Multi-pass chunking, embedding, and storage
            CHUNK_TIERS = [
                ("small", 1024, 100),
                ("medium", 2048, 200),
                ("large", 4096, 400),
                ("xlarge", 8192, 800),
            ]
            doc_context = f"Document: {parsed.filename} (type: {parsed.doc_type}, category: {category})"
            if doc_summary:
                doc_context += f"\nSummary: {doc_summary}"
            total_chunks = 0
            chunks = []  # ensure defined even if all sheets de-dup to zero text chunks


            # Structured handling for spreadsheets: clean sheets -> DuckDB + schema +
            # row narratives; messy sheets -> deterministic region narratives. Returns
            # which clean sheets fully succeeded so we de-dup their full text below.
            # Mirrors the sync pipeline so both ingestion paths behave identically.
            is_spreadsheet = parsed.doc_type in SPREADSHEET_DOC_TYPES
            is_docx = parsed.doc_type == "docx"
            is_pptx = parsed.doc_type == "pptx"
            # No artifact writes occur before this point. A parser failure must
            # not initialize vector/embedding storage just to delete nonexistent data.
            if earlier:
                job.staged_id = doc_id
            else:
                job.doc_id = doc_id
            self.update_step(job.job_id, IngestStep.STORING, "Indexing extracted tables and figures")
            text_sheets, enriched_prose, figure_records = await index_prepared(
                prepared, doc_id, job.acl_groups, category, vector_store, metadata_store,
                dataset_id=job.dataset_id, strict=bool(earlier),
            )

            # Re-summarize when figures substantially grew the text
            if enriched_prose and len(enriched_prose) > len(parsed.text or "") + 200:
                try:
                    from src.ingestion.metadata_extractor import extract_metadata as _extract_meta
                    self.update_step(job.job_id, IngestStep.EXTRACTING_METADATA,
                                     "Re-extracting metadata from figure-enriched text…")
                    metadata = await asyncio.to_thread(
                        _extract_meta, enriched_prose, parsed.filename,
                    )
                    if metadata.get("summary") or not earlier:
                        doc_summary = metadata.get("summary", "") or doc_summary
                        job.metadata_tags = metadata
                    if doc_summary:
                        doc_context = (
                            f"Document: {parsed.filename} (type: {parsed.doc_type}, "
                            f"category: {category})\nSummary: {doc_summary}"
                        )
                except Exception as meta_err:
                    logger.warning(f"Enriched metadata extract failed: {meta_err}")

            # Text for multi-tier chunking and knowledge graph
            kg_source_text = enriched_prose if enriched_prose else parsed.text
            chunk_source_text = kg_source_text

            for tier_name, tier_size, tier_overlap in CHUNK_TIERS:
                self.update_step(job.job_id, IngestStep.CHUNKING, f"Chunking at {tier_name} ({tier_size} chars)")
                if is_spreadsheet:
                    # Structure-aware, row-atomic chunks for messy + failed-clean sheets
                    # only. Clean sheets already in the structured store contribute none.
                    tier_chunks = build_tier_chunks(text_sheets, chunk_size=tier_size)
                    # Index embedded-image figure prose alongside row narratives
                    if enriched_prose and "## Embedded figures" in enriched_prose:
                        from src.ingestion.chunker import Chunk
                        fig_only = enriched_prose.split("## Embedded figures", 1)[-1].strip()
                        if fig_only:
                            extra = chunk_text(fig_only, chunk_size=tier_size, chunk_overlap=tier_overlap)
                            base_i = len(tier_chunks)
                            for j, c in enumerate(extra):
                                tier_chunks.append(
                                    Chunk(text=c.text, index=base_i + j, start_char=c.start_char)
                                )
                elif settings.technical_structure_enabled and parsed.doc_type in ('pdf', 'docx', 'vsdx', 'markdown', 'text'):
                    from src.ingestion.technical_chunks import build_technical_chunks
                    tier_chunks = build_technical_chunks(prepared, tier_size)
                elif parsed.doc_type in PAGED_TYPES or is_docx or is_pptx:
                    tier_chunks = document_passages(prepared, enriched_prose, tier_size, tier_overlap)
                elif enriched_prose:
                    tier_chunks = chunk_text(chunk_source_text or "", chunk_size=tier_size, chunk_overlap=tier_overlap)
                else:
                    tier_chunks = chunk_text(parsed.text, chunk_size=tier_size, chunk_overlap=tier_overlap)

                self.update_step(job.job_id, IngestStep.EMBEDDING, f"Embedding {len(tier_chunks)} {tier_name} chunks")
                from src.ingestion.technical_chunks import index_text
                texts = [index_text(doc_context, c) for c in tier_chunks]
                from src.ingestion.technical_chunks import chunk_metadata, index_text
                metadatas = [
                    ChunkMetadata(
                        doc_id=doc_id, filename=parsed.filename, doc_type=parsed.doc_type,
                        chunk_index=c.index, start_char=c.start_char,
                        acl_groups=job.acl_groups, category=category,
                        chunk_size_tier=tier_name, **chunk_metadata(c),
                    )
                    for c in tier_chunks
                ]
                vectors = await asyncio.to_thread(embed_texts, texts, "passage") if texts else []

                self.update_step(job.job_id, IngestStep.STORING, f"Storing {tier_name} chunks")
                if vectors:
                    await asyncio.to_thread(vector_store.upsert, texts=texts, vectors=vectors, metadatas=metadatas)

                if tier_name == "medium":
                    total_chunks = len(tier_chunks)
                    chunks = tier_chunks  # use medium tier for entity extraction
                    job.chunk_count = total_chunks  # show count in UI immediately

            # Index figure evidence in the normal lookup tier. Large Visio pages
            # use multiple bounded chunks that retain the same source image reference.
            if figure_records:
                from src.ingestion.prepared_index import figure_index_entries
                figure_entries = list(figure_index_entries(figure_records))
                self.update_step(
                    job.job_id, IngestStep.EMBEDDING,
                    f"Embedding {len(figure_entries)} dedicated figure chunks",
                )
                figure_texts = [
                    f"{doc_context}\n\n{text}"
                    for record, text in figure_entries
                ]
                figure_metas = [
                    ChunkMetadata(
                        doc_id=doc_id, filename=parsed.filename, doc_type=parsed.doc_type,
                        chunk_index=total_chunks + i, start_char=0,
                        acl_groups=job.acl_groups, category=category,
                        chunk_size_tier="medium", content_type="figure",
                        figure_id=record.figure_id, figure_kind=record.kind,
                        page=record.page + 1 if record.page is not None else None,
                        slide=record.slide + 1 if record.slide is not None else None,
                        body_index=record.body_index,
                        section_title=record.section_path[-1] if record.section_path else None,
                        caption=record.caption or None,
                        source_locator=(
                            f"Figure {record.figure_id}"
                            + (f", page {record.page + 1}" if record.page is not None else "")
                            + (f", slide {record.slide + 1}" if record.slide is not None else "")
                            + (f", {' > '.join(record.section_path)}" if record.section_path else "")
                        ),
                    )
                    for i, (record, _) in enumerate(figure_entries)
                ]
                figure_vectors = await asyncio.to_thread(
                    embed_texts, figure_texts, "passage",
                )
                if figure_vectors:
                    await asyncio.to_thread(
                        vector_store.upsert,
                        texts=figure_texts, vectors=figure_vectors, metadatas=figure_metas,
                    )
                    total_chunks += len(figure_entries)
                    job.chunk_count = total_chunks

            # Embed the summary as a dedicated "summary" tier for fast document discovery
            if doc_summary:
                self.update_step(job.job_id, IngestStep.EMBEDDING, "Embedding document summary")
                summary_text = f"{doc_context}\n{doc_summary}"
                summary_vector = await asyncio.to_thread(embed_texts, [summary_text])
                if summary_vector:
                    from src.retrieval.models import ChunkMetadata
                    summary_meta = ChunkMetadata(
                        doc_id=doc_id, filename=parsed.filename, doc_type=parsed.doc_type,
                        chunk_index=-1, start_char=0, acl_groups=job.acl_groups,
                        category=category, chunk_size_tier="summary",
                    )
                    await asyncio.to_thread(
                        vector_store.upsert,
                        texts=[summary_text], vectors=summary_vector, metadatas=[summary_meta],
                    )

            from src.api.routes_ingest import get_schema_registry
            from src.datasets.service import record_document, replace_document
            found = {"chunk_count": total_chunks, "summary": doc_summary, "metadata_tags": {
                **job.metadata_tags, "document_identity": parsed.metadata.get("document_identity", {}),
                "ingestion_warnings": prepared.warnings}}
            if earlier:
                self.update_step(job.job_id, IngestStep.STORING, "Replacing the earlier version")
                # A shutdown waits for this, so that it can't stop halfway.
                swap = asyncio.create_task(replace_document(
                    metadata_store, vector_store, get_schema_registry(), doc_id=job.doc_id, staged_id=doc_id, **found))
                try:
                    await asyncio.shield(swap)
                except asyncio.CancelledError:
                    await asyncio.wait([swap])
                    raise
                doc_id, job.staged_id = job.doc_id, ""
                job.build_graph = await self._is_in_graph(job)
            else:
                from src.sources.storage import OriginalStore
                await asyncio.to_thread(OriginalStore().retain, file_path, doc_id, content_hash, parsed.filename)
                await record_document(
                    metadata_store, vector_store, get_schema_registry(), inherited=job.inherited_groups,
                    doc_id=doc_id, filename=parsed.filename, doc_type=parsed.doc_type,
                    acl_groups=job.acl_groups, uploaded_by=job.uploaded_by, category=category,
                    content_hash=content_hash, dataset_id=job.dataset_id, source_url=job.source_url, **found,
                )
            if category and category != "uncategorized" and not earlier:
                existing = await metadata_store.get_category(category)
                if not existing:
                    await metadata_store.add_category(
                        name=category, description="", acl_groups=job.acl_groups, routing_keywords=[],
                    )

            # (Spreadsheet structured ingest + de-dup happened in the chunking loop above.)

            # Step 6: Build knowledge graph via LightRAG.
            # Spreadsheet cell grids skip KG (DuckDB covers them). When Excel has
            # embedded figure prose, run KG on that figure text only.
            spreadsheet_figure_kg = ""
            if is_spreadsheet and enriched_prose and "## Embedded figures" in enriched_prose:
                spreadsheet_figure_kg = enriched_prose.split("## Embedded figures", 1)[-1].strip()

            if is_spreadsheet and not spreadsheet_figure_kg:
                self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES,
                    "Skipped (structured data — knowledge graph not applicable)")
            elif job.build_graph and (not is_spreadsheet or spreadsheet_figure_kg):
                kg_text = spreadsheet_figure_kg or kg_source_text or parsed.text or ""
                if earlier:  # Several at once would use up each other's time.
                    async with self._graph_rebuild_lock:
                        await self._build_knowledge_graph(job, kg_text, doc_id)
                else:
                    await self._build_knowledge_graph(job, kg_text, doc_id)
            else:
                self.update_step(job.job_id, IngestStep.EXTRACTING_ENTITIES, "Skipped (knowledge graph disabled)")

            # Done
            if earlier:
                known = (earlier.metadata_tags or {}).get("ingestion_warnings") or []
                job.progress = " ".join(["Read again, and in use now.", *(w for w in job.warnings if w not in known)])
            self.complete_job(job.job_id, doc_id=doc_id, chunk_count=total_chunks,
                              entity_count=job.entity_count, relationship_count=job.relationship_count)

            # Cleanup temp file
            try:
                file_path.unlink(missing_ok=True)
            except Exception:
                pass

        finally:
            from src.figures.storage import FigureStore
            FigureStore().discard(prepared.figure_staging)


# Singleton
ingest_queue = IngestQueue()
