import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from src.ingestion.isolation import extract_in_worker
from src.ingestion.prepared_index import index_prepared
from src.ingestion.chunker import chunk_text
from src.ingestion.page_numbers import PAGED_TYPES, paged_passages
from src.ingestion.technical_chunks import build_technical_chunks, chunk_metadata, index_text
from src.config import settings
from src.ingestion.embedder import embed_texts
from src.ingestion.tabular_ingest import SPREADSHEET_DOC_TYPES
from src.ingestion.tabular_chunker import build_tier_chunks
from src.retrieval.models import ChunkMetadata
from src.retrieval.vector_store import VectorStore
from src.db.metadata import MetadataStore
from src.knowledge.categorizer import categorize_document

logger = logging.getLogger(__name__)


@dataclass
class IngestResult:
    doc_id: str
    filename: str
    doc_type: str
    chunk_count: int
    warnings: list[str] = field(default_factory=list)


from src.figures.storage import track_ingestion


@track_ingestion
async def ingest_document(
    file_path,
    acl_groups,
    uploaded_by,
    vector_store,
    metadata_store,
    category="",
    chunk_size=1024,
    chunk_overlap=100,
    auto_categorize=False,
    original_filename="",
    dataset_id=None,
    follows_dataset=False,
):
    doc_id = str(uuid.uuid4())
    prepared = await extract_in_worker(Path(file_path), original_filename or Path(file_path).name)
    try:
        import hashlib
        with Path(file_path).open("rb") as source:
            content_hash = hashlib.file_digest(source, "sha256").hexdigest()
        parsed = prepared.parsed

        if not category and auto_categorize:
            cat_result = categorize_document(
                filename=parsed.filename,
                doc_type=parsed.doc_type,
                text_preview=parsed.text[:500],
                metadata_store=metadata_store,
            )
            if cat_result.is_new:
                await metadata_store.add_proposal(
                    proposed_name=cat_result.category,
                    proposed_description=cat_result.description,
                    proposed_acl_groups=cat_result.suggested_acl_groups,
                    proposed_keywords=cat_result.suggested_keywords,
                    proposed_by="auto-categorizer",
                )
                category = "uncategorized"
            else:
                category = cat_result.category
        # Inherit default ACL from category if none provided
        if not acl_groups and category and category != "uncategorized":
            cat_record = await metadata_store.get_category(category)
            if cat_record and cat_record.acl_groups:
                acl_groups = cat_record.acl_groups

        # Generate LLM document summary for contextual enrichment
        from src.generation.llm_client import generate as llm_generate
        import logging
        doc_summary = ""
        try:
            doc_summary = llm_generate(
                system_prompt="Summarize ALL items in this document in 2-4 sentences. List EVERY company, contract, or award mentioned — do not omit any. Include names, amounts, and dates.",
                user_prompt=parsed.text[:6000],
                temperature=0.0, max_tokens=1024,
            )
            logging.getLogger(__name__).info(f"Document summary: {doc_summary[:100]}")
        except Exception as e:
            logging.getLogger(__name__).warning(f"Summary generation failed: {e}")

        # Multi-pass indexing: store chunks at multiple granularities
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
        chunks = []  # medium-tier chunks, retained for the return/entity count

        is_spreadsheet = parsed.doc_type in SPREADSHEET_DOC_TYPES
        is_docx = parsed.doc_type == "docx"
        is_pptx = parsed.doc_type == "pptx"
        text_sheets, enriched_prose, figure_records = await index_prepared(
            prepared, doc_id, acl_groups, category, vector_store, metadata_store,
            dataset_id=dataset_id,
        )

        if enriched_prose and len(enriched_prose) > len(parsed.text or "") + 200:
            try:
                doc_summary = llm_generate(
                    system_prompt=(
                        "Summarize ALL items in this document in 2-4 sentences. "
                        "Include names, amounts, hostnames, IPs, and dates when present."
                    ),
                    user_prompt=enriched_prose[:6000],
                    temperature=0.0, max_tokens=1024,
                )
                if doc_summary:
                    doc_context = (
                        f"Document: {parsed.filename} (type: {parsed.doc_type}, "
                        f"category: {category})\nSummary: {doc_summary}"
                    )
            except Exception as se:
                logger.warning(f"Enriched summary generation failed: {se}")

        kg_source_text = enriched_prose if enriched_prose else parsed.text
        chunk_source = kg_source_text

        for tier_name, tier_size, tier_overlap in CHUNK_TIERS:
            if is_spreadsheet:
                # Structure-aware, row-atomic chunks for messy + failed-clean sheets
                # only. Clean sheets already in the structured store contribute none.
                tier_chunks = build_tier_chunks(text_sheets, chunk_size=tier_size)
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
                tier_chunks = build_technical_chunks(prepared, tier_size)
            elif parsed.doc_type in PAGED_TYPES:
                tier_chunks = paged_passages(prepared, enriched_prose, tier_size, tier_overlap)
            elif is_docx or is_pptx or enriched_prose:
                tier_chunks = chunk_text(chunk_source or "", chunk_size=tier_size, chunk_overlap=tier_overlap)
            else:
                tier_chunks = chunk_text(parsed.text, chunk_size=tier_size, chunk_overlap=tier_overlap)
            texts = [index_text(doc_context, c) for c in tier_chunks]
            metadatas = [
                ChunkMetadata(
                    doc_id=doc_id,
                    filename=parsed.filename,
                    doc_type=parsed.doc_type,
                    chunk_index=c.index,
                    start_char=c.start_char,
                    acl_groups=acl_groups,
                    category=category,
                    chunk_size_tier=tier_name, **chunk_metadata(c),
                )
                for c in tier_chunks
            ]
            vectors = embed_texts(texts) if texts else []
            if vectors:
                vector_store.upsert(texts=texts, vectors=vectors, metadatas=metadatas)
            if tier_name == "medium":
                total_chunks = len(tier_chunks)  # report medium tier count
                chunks = tier_chunks  # use medium tier for entity extraction

        if figure_records:
            from src.ingestion.prepared_index import figure_index_entries
            figure_entries = list(figure_index_entries(figure_records))
            figure_texts = [
                f"{doc_context}\n\n{text}"
                for record, text in figure_entries
            ]
            figure_metas = [
                ChunkMetadata(
                    doc_id=doc_id, filename=parsed.filename, doc_type=parsed.doc_type,
                    chunk_index=total_chunks + i, start_char=0,
                    acl_groups=acl_groups, category=category,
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
            figure_vectors = embed_texts(figure_texts) if figure_texts else []
            if figure_vectors:
                vector_store.upsert(
                    texts=figure_texts, vectors=figure_vectors, metadatas=figure_metas,
                )
                total_chunks += len(figure_entries)
        from src.sources.storage import OriginalStore
        import asyncio
        await asyncio.to_thread(OriginalStore().retain, file_path, doc_id, content_hash, parsed.filename)
        await metadata_store.add_document(
            doc_id=doc_id,
            filename=parsed.filename,
            doc_type=parsed.doc_type,
            acl_groups=acl_groups,
            chunk_count=total_chunks,
            uploaded_by=uploaded_by,
            category=category, content_hash=content_hash,
            dataset_id=dataset_id or 0,
            metadata_tags={"document_identity": parsed.metadata.get("document_identity", {}), "ingestion_warnings": prepared.warnings},
            own_groups=False if follows_dataset else None,
        )
        if follows_dataset:
            from src.api.routes_ingest import get_schema_registry
            from src.datasets.service import align_document
            await align_document(metadata_store, vector_store, get_schema_registry(), doc_id)
        # (Spreadsheet structured ingest + de-dup happened in the chunking loop above.)
        # Ensure category exists in categories table
        if category and category != "uncategorized":
            existing = await metadata_store.get_category(category)
            if not existing:
                await metadata_store.add_category(
                    name=category, description="", acl_groups=acl_groups, routing_keywords=[],
                )
        # Knowledge graph: full text for PDF/DOCX/PPTX; figure-only for Excel with
        # images; skip pure spreadsheet cell dumps.
        spreadsheet_figure_kg = ""
        graph_warnings = []
        if is_spreadsheet and enriched_prose and "## Embedded figures" in enriched_prose:
            spreadsheet_figure_kg = enriched_prose.split("## Embedded figures", 1)[-1].strip()
        if not is_spreadsheet or spreadsheet_figure_kg:
            from src.knowledge.graph_rag import insert_document as lightrag_insert
            try:
                await lightrag_insert(
                    spreadsheet_figure_kg or kg_source_text or parsed.text,
                    doc_id=doc_id,
                    filename=parsed.filename,
                )
            except Exception as error:
                warning = f"Knowledge graph failed: {str(error)[:300]}"
                logger.warning(warning)
                graph_warnings.append(warning)
        return IngestResult(
            doc_id=doc_id,
            filename=parsed.filename,
            doc_type=parsed.doc_type,
            chunk_count=total_chunks,
            warnings=graph_warnings,
        )

    except BaseException:
        vector_store.delete_by_doc_id(doc_id)
        await metadata_store.delete_document(doc_id)
        from src.ingestion.tabular_ingest import cleanup_spreadsheet_tables
        await cleanup_spreadsheet_tables(doc_id, metadata_store)
        raise

    finally:
        from src.figures.storage import FigureStore
        FigureStore().discard(prepared.figure_staging)
