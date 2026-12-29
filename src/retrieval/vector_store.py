from __future__ import annotations
import re
import logging
import uuid

import lancedb
import pyarrow as pa

from src.config import settings
from src.retrieval.models import ChunkMetadata, RetrievedChunk

logger = logging.getLogger(__name__)


def _detect_vector_size() -> int:
    """Detect embedding dimension from config or by calling the embedding endpoint."""
    if settings.embedding_dimension > 0:
        return settings.embedding_dimension
    try:
        from src.ingestion.embedder import embed_texts
        vectors = embed_texts(["dimension probe"])
        dim = len(vectors[0])
        settings.embedding_dimension = dim
        return dim
    except Exception:
        return 4096  # safe default for large models


class VectorStore:
    _cross_encoder = None  # class-level cache for CrossEncoder model
    _cross_encoder_model = None  # class-level cache for the raw CrossEncoder

    def __init__(self):
        self.db = lancedb.connect(settings.lancedb_path)
        self.table_name = settings.lancedb_table_name
        self._table = None

    @classmethod
    def _get_cross_encoder(cls):
        """Lazy-load and cache the CrossEncoder reranker (loads model once)."""
        if cls._cross_encoder is None:
            from lancedb.rerankers import CrossEncoderReranker
            cls._cross_encoder = CrossEncoderReranker(column="text")
            logger.info("CrossEncoder model loaded and cached")
        return cls._cross_encoder

    @classmethod
    def _get_cross_encoder_model(cls):
        """Lazy-load and cache a raw sentence_transformers CrossEncoder for
        scoring explicit (query, text) pairs (the lancedb reranker only drives
        Lance query pipelines)."""
        # NOTE: cached for the process lifetime; changing settings.rerank_model needs a restart.
        if cls._cross_encoder_model is None:
            import os
            from sentence_transformers import CrossEncoder
            offline = os.environ.get("HF_HUB_OFFLINE", "").strip() in ("1", "true", "True")
            offline = offline or os.environ.get("TRANSFORMERS_OFFLINE", "").strip() in (
                "1", "true", "True"
            )
            cls._cross_encoder_model = CrossEncoder(
                settings.rerank_model,
                local_files_only=offline,
            )
        return cls._cross_encoder_model

    @property
    def table(self):
        if self._table is None:
            self._table = self._ensure_table()
        return self._table

    def _build_schema(self) -> pa.Schema:
        dim = _detect_vector_size()
        return pa.schema([
            pa.field("id", pa.string()),
            pa.field("text", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), dim)),
            pa.field("doc_id", pa.string()),
            pa.field("filename", pa.string()),
            pa.field("doc_type", pa.string()),
            pa.field("chunk_index", pa.int32()),
            pa.field("start_char", pa.int32()),
            pa.field("acl_groups", pa.list_(pa.string())),
            pa.field("category", pa.string()),
            pa.field("chunk_size_tier", pa.string()),
            pa.field("page", pa.int32()),
            pa.field("page_end", pa.int32()),
            pa.field("speaker", pa.string()),
            pa.field("utterance_type", pa.string()),
            pa.field("content_type", pa.string()),
            pa.field("figure_id", pa.string()),
            pa.field("figure_kind", pa.string()),
            pa.field("body_index", pa.int32()),
            pa.field("section_title", pa.string()),
            pa.field("caption", pa.string()),
            pa.field("source_locator", pa.string()),
            pa.field("slide", pa.int32()),
            pa.field("section_id", pa.string()),
            pa.field("section_path", pa.string()),
            pa.field("evidence_role", pa.string()),
        ])

    def _ensure_table(self):
        try:
            table = self.db.open_table(self.table_name)
        except Exception:
            table = self.db.create_table(self.table_name, schema=self._build_schema())
            logger.info(f"Created LanceDB table '{self.table_name}'")
        self._ensure_figure_columns(table)
        self._ensure_indexes(table)
        return table

    def _ensure_figure_columns(self, table):
        """Add nullable figure provenance columns to pre-existing tables."""
        try:
            existing = set(table.schema.names)
            expressions = {
                "page_end": "CAST(NULL AS INT)",
                "content_type": "'text'",
                "figure_id": "CAST(NULL AS STRING)",
                "figure_kind": "CAST(NULL AS STRING)",
                "body_index": "CAST(NULL AS INT)",
                "section_title": "CAST(NULL AS STRING)",
                "caption": "CAST(NULL AS STRING)",
                "source_locator": "CAST(NULL AS STRING)",
                "slide": "CAST(NULL AS INT)",
                "section_id": "''", "section_path": "''", "evidence_role": "''",
            }
            missing = {name: expr for name, expr in expressions.items() if name not in existing}
            if missing:
                table.add_columns(missing)
                logger.info(
                    "Added figure provenance columns to LanceDB table '%s': %s",
                    self.table_name, ", ".join(missing),
                )
        except Exception as e:
            # Reads remain available even if an older LanceDB build cannot alter
            # the table. upsert filters fields to the physical schema below.
            logger.warning(f"Could not add figure provenance columns: {e}")

    def _ensure_indexes(self, table):
        """Create FTS and scalar indexes if not present."""
        try:
            existing = {idx["name"] if isinstance(idx, dict) else str(idx) for idx in table.list_indices()}
        except Exception:
            existing = set()

        try:
            if not any("fts" in name.lower() or "text" in name.lower() for name in existing):
                table.create_fts_index("text", replace=True)
                logger.info("Created FTS index on 'text'")
        except Exception as e:
            logger.warning(f"Could not create FTS index: {e}")

        for field, idx_type in [("doc_id", None), ("acl_groups", "LABEL_LIST")]:
            try:
                if not any(field in name for name in existing):
                    if idx_type:
                        table.create_scalar_index(field, index_type=idx_type)
                    else:
                        table.create_scalar_index(field)
                    logger.info(f"Created scalar index on '{field}'")
            except Exception as e:
                logger.debug(f"Index on '{field}': {e}")

    def _build_acl_filter(self, user_groups: list[str]) -> str | None:
        if not user_groups:
            return "1 = 0"
        if "ALL" in user_groups:
            return None
        quoted = ", ".join("'" + g.replace("'", "''") + "'" for g in user_groups)
        return f"array_has_any(acl_groups, make_array({quoted}))"

    def _build_filter(self, user_groups: list[str], tier: str | None = None, doc_ids: list[str] | None = None) -> str | None:
        """Build combined ACL + tier + doc_id filter."""
        parts = []
        acl = self._build_acl_filter(user_groups)
        if acl:
            parts.append(acl)
        if tier:
            parts.append("chunk_size_tier = '" + tier.replace("'", "''") + "'")
        if doc_ids == []:
            parts.append("1 = 0")
        elif doc_ids is not None:
            quoted = ", ".join("'" + d.replace("'", "''") + "'" for d in doc_ids)
            parts.append(f"doc_id IN ({quoted})")
        return " AND ".join(parts) if parts else None

    def _results_to_chunks(self, results: list[dict]) -> list[RetrievedChunk]:
        chunks = []
        for row in results:
            meta = ChunkMetadata(
                doc_id=row["doc_id"],
                filename=row["filename"],
                doc_type=row["doc_type"],
                chunk_index=row["chunk_index"],
                start_char=row.get("start_char", 0),
                acl_groups=row["acl_groups"],
                category=row.get("category", ""),
                chunk_size_tier=row.get("chunk_size_tier", "medium"),
                page=row.get("page"), page_end=row.get("page_end"),
                speaker=row.get("speaker"),
                utterance_type=row.get("utterance_type"),
                content_type=row.get("content_type") or "text",
                figure_id=row.get("figure_id"),
                figure_kind=row.get("figure_kind"),
                body_index=row.get("body_index"),
                section_title=row.get("section_title"),
                caption=row.get("caption"),
                source_locator=row.get("source_locator"),
                slide=row.get("slide"),
                section_id=row.get("section_id") or "", section_path=row.get("section_path") or "",
                evidence_role=row.get("evidence_role") or "",
            )
            # LanceDB returns _distance (lower=better) or _relevance_score
            score = row.get("_relevance_score", 0.0)
            if score == 0.0 and "_distance" in row:
                score = 1.0 / (1.0 + row["_distance"])
            chunks.append(RetrievedChunk(text=row["text"], score=score, metadata=meta))
        return chunks

    def upsert(self, texts: list[str], vectors: list[list[float]], metadatas: list[ChunkMetadata]) -> list[str]:
        # Avoid a second local-model load when creating the first table. The
        # isolated embedding result already provides the exact dimension.
        if vectors and settings.embedding_dimension <= 0:
            settings.embedding_dimension = len(vectors[0])
        records = []
        schema_names = set(self.table.schema.names)
        for text, vector, meta in zip(texts, vectors, metadatas):
            record = meta.model_dump()
            record["id"] = str(uuid.uuid4())
            record["text"] = text
            record["vector"] = vector
            # Ensure nullable fields have defaults for PyArrow
            record.setdefault("page", None)
            record.setdefault("speaker", None)
            record.setdefault("utterance_type", None)
            records.append({k: v for k, v in record.items() if k in schema_names})
        self.table.add(records)
        return [r["id"] for r in records]

    def docs_without_summary(self, user_groups: list[str], doc_ids: list[str] | None = None) -> list[str]:
        """Documents the user may read that have text but no summary."""
        def docs(tier):
            return {row["doc_id"] for row in self.table.search().where(
                self._build_filter(user_groups, tier, doc_ids)).select(["doc_id"]).limit(None).to_list()}
        return sorted(docs("xlarge") - docs("summary"))

    def passages_without_page(self, doc_id: str) -> list[dict]:
        """Text passages and table rows of one document that have no page."""
        return (self.table.search().where(
            f"doc_id = '{doc_id}' AND page IS NULL AND content_type = 'text' AND chunk_size_tier != 'summary'")
            .select(["id", "text", "chunk_size_tier", "chunk_index"]).limit(None).to_list())

    def set_pages(self, pages: dict[str, tuple[int, int]]) -> None:
        """Set the first and last page of passages, by row ID. Nothing else changes."""
        if not pages:
            return
        schema = pa.schema([("id", pa.string()), ("page", pa.int32()), ("page_end", pa.int32())])
        self.table.merge_insert("id").when_matched_update_all().execute(pa.Table.from_pylist(
            [{"id": row_id, "page": first, "page_end": last} for row_id, (first, last) in pages.items()], schema))

    def search(self, vector: list[float], user_groups: list[str], top_k: int = 10, tier: str | None = None, doc_ids: list[str] | None = None) -> list[RetrievedChunk]:
        """Semantic-only vector search."""
        query = self.table.search(vector).limit(top_k)
        combined = self._build_filter(user_groups, tier, doc_ids)
        if combined:
            query = query.where(combined)
        return self._results_to_chunks(query.to_list())

    def hybrid_search(self, vector: list[float], text_query: str, user_groups: list[str], top_k: int = 10, tier: str | None = None, doc_ids: list[str] | None = None) -> list[RetrievedChunk]:
        """Hybrid search: vector + BM25 FTS with RRF fusion."""
        from lancedb.rerankers import RRFReranker

        combined = self._build_filter(user_groups, tier, doc_ids)
        try:
            query = (
                self.table.search(query_type="hybrid")
                .vector(vector)
                .text(text_query)
                .rerank(reranker=RRFReranker())
                .limit(top_k)
            )
            if combined:
                query = query.where(combined, prefilter=True)
            return self._results_to_chunks(query.to_list())
        except Exception as e:
            logger.warning(f"Hybrid search failed, falling back to semantic: {e}")
            return self.search(vector, user_groups, top_k, tier, doc_ids)

    def hybrid_search_reranked(self, vector: list[float], text_query: str, user_groups: list[str], top_k: int = 10, tier: str | None = None, doc_ids: list[str] | None = None) -> list[RetrievedChunk]:
        """Hybrid search with CrossEncoder reranking for highest quality."""
        combined = self._build_filter(user_groups, tier, doc_ids)
        try:
            reranker = self._get_cross_encoder()
            query = (
                self.table.search(query_type="hybrid")
                .vector(vector)
                .text(text_query)
                .rerank(reranker=reranker)
                .limit(top_k)
            )
            if combined:
                query = query.where(combined, prefilter=True)
            return self._results_to_chunks(query.to_list())
        except Exception as e:
            logger.warning(f"Reranked search failed, falling back to hybrid: {e}")
            return self.hybrid_search(vector, text_query, user_groups, top_k, tier, doc_ids)

    def search_figures(self, vector, query, user_groups, doc_ids, top_k=5, kind=None, *, authorized_doc_ids=None):
        from lancedb.rerankers import RRFReranker
        # Only callers that resolved the authoritative catalog ACL may supply this
        # scope. Intersect it with the requested documents and fail closed when empty.
        # Ingestion-time row ACLs can lag behind later document permission edits.
        if authorized_doc_ids is not None:
            doc_ids = [d for d in (doc_ids or []) if d in set(authorized_doc_ids)]
            if not user_groups or not doc_ids:
                return []
            combined = self._build_filter(["ALL"], "medium", doc_ids)
        else:
            combined = self._build_filter(user_groups, "medium", doc_ids)
        parts = [combined, "content_type = 'figure'"]
        if kind:
            parts.append("figure_kind = '" + kind.replace("'", "''") + "'")
        where = " AND ".join(p for p in parts if p)
        try:
            result = (self.table.search(query_type="hybrid").vector(vector).text(query)
                      .where(where, prefilter=True).rerank(RRFReranker()).limit(top_k).to_list())
        except Exception:
            result = self.table.search(vector).where(where, prefilter=True).limit(top_k).to_list()
        return self._results_to_chunks(result)

    def figure_row_ids(self, doc_id):
        where = "doc_id = '" + doc_id.replace("'", "''") + "' AND content_type = 'figure'"
        return [r["id"] for r in self.table.search().where(where).select(["id"]).limit(10000).to_list()]

    def synchronize_document_acl(self, doc_id: str | list[str], groups: list[str]) -> bool:
        """Repair ingestion-time row permissions from the authoritative catalog, for one
        document or for several that have the same groups.

        Check all tiers in bounded batches; update only when permissions differ.
        Existing vectors, text, figure captions, and source IDs remain unchanged.
        """
        if self.table_name not in self.db.table_names():
            return False
        ids = [doc_id] if isinstance(doc_id, str) else doc_id
        where = "doc_id IN (" + ",".join("'" + i.replace("'", "''") + "'" for i in ids) + ")"
        desired = sorted(set(groups))
        offset = 0
        while True:
            rows = (self.table.search().where(where).select(["acl_groups"])
                    .offset(offset).limit(1000).to_list())
            if any(set(r.get("acl_groups") or []) != set(desired) for r in rows):
                if desired:
                    self.table.update(where=where, values={"acl_groups": desired})
                else:
                    # Lance cannot infer the element type of an empty Python list.
                    self.table.update(where=where, values_sql={"acl_groups": "array_except(acl_groups, acl_groups)"})
                return True
            if len(rows) < 1000:
                return False
            offset += len(rows)

    def delete_ids(self, ids):
        if ids:
            quoted = ",".join("'" + value.replace("'", "''") + "'" for value in ids)
            self.table.delete("id IN (" + quoted + ")")

    def delete_figures_by_doc(self, doc_id):
        self.table.delete("doc_id = '" + doc_id.replace("'", "''") + "' AND content_type = 'figure'")

    def rerank_chunks(self, chunks, text_query, top_n, boosts=None):
        """Rerank the top_n highest-scoring non-synthetic chunks with a
        CrossEncoder so they lead (ordered by relevance), re-adding the
        doc-level feedback boost. Mutates chunk.score in place and returns
        the same list. Fail-open: any error leaves scores unchanged."""
        boosts = boosts or {}
        SYNTHETIC = {"map-reduce", "knowledge-graph", "metadata-context"}
        if not chunks or len(chunks) < 2:
            return chunks
        regular = [c for c in chunks if c.metadata.doc_id not in SYNTHETIC]
        if len(regular) < 2:
            return chunks
        try:
            model = self._get_cross_encoder_model()
        except Exception as e:
            logger.warning(f"Rerank model load failed, skipping rerank: {e}")
            return chunks

        regular.sort(key=lambda c: c.score, reverse=True)
        head = regular[:top_n]
        tail = regular[top_n:]
        try:
            raw = list(model.predict([(text_query, c.text) for c in head]))
        except Exception as e:
            logger.warning(f"Rerank predict failed, skipping rerank: {e}")
            return chunks

        lo, hi = min(raw), max(raw)
        span = (hi - lo) or 1.0
        tail_max = max((c.score for c in tail), default=0.0)
        base = tail_max + 0.01  # guarantee reranked head leads the tail
        for c, r in zip(head, raw):
            norm = (r - lo) / span  # [0, 1]
            c.score = base + norm + boosts.get(c.metadata.doc_id, 0.0)
        return chunks

    def get_chunks_by_doc(self, doc_id: str, limit: int | None = 200, tier: str | None = None) -> list[RetrievedChunk]:
        """Retrieve chunks for a document, optionally filtered by tier. ``limit=None`` returns all of them."""
        try:
            where = "doc_id = '" + doc_id.replace("'", "''") + "'"
            if tier:
                where += f" AND chunk_size_tier = '{tier}'"
            columns = [name for name in self.table.schema.names if name != "vector"]
            results = self.table.search().where(where).select(columns).limit(limit).to_list()
            chunks = self._results_to_chunks(results)
            chunks.sort(key=lambda c: c.metadata.chunk_index)
            return chunks
        except Exception as e:
            logger.warning(f"get_chunks_by_doc failed: {e}")
            return []

    def read_citation_candidates(self, doc_id: str, user_groups: list[str], *, chunk_index: int,
                                 chunk_size_tier: str, start_char: int):
        """Exact indexed location, ACL-filtered; caller additionally verifies the evidence hash."""
        import re
        if chunk_index < 0 or start_char < 0 or not re.fullmatch(r"[a-z_]{1,32}", chunk_size_tier):
            return []
        where = self._build_filter(user_groups, doc_ids=[doc_id])
        where += (f" AND chunk_index = {int(chunk_index)} AND start_char = {int(start_char)}"
                  f" AND chunk_size_tier = '{chunk_size_tier}'")
        return self._results_to_chunks(self.table.search().where(where).limit(32).to_list())

    def read_document_page(self, doc_id: str, user_groups: list[str], *, offset=0, limit=100):
        """Read indexed passages directly, with explicit pagination and no embedding."""
        where = self._build_filter(user_groups, doc_ids=[doc_id])
        where += " AND chunk_size_tier IN ('medium', 'table_row')"
        rows = self.table.search().where(where).offset(offset).limit(limit + 1).to_list()
        return self._results_to_chunks(rows[:limit]), len(rows) > limit

    def expand_window(self, chunks: list[RetrievedChunk], window: int = 3) -> list[RetrievedChunk]:
        """Pull neighboring chunks from the same document and tier."""
        if not chunks:
            return chunks

        # Detect the dominant tier from input chunks to stay consistent
        tier_counts: dict[str, int] = {}
        for c in chunks:
            t = c.metadata.chunk_size_tier
            tier_counts[t] = tier_counts.get(t, 0) + 1
        dominant_tier = max(tier_counts, key=tier_counts.get) if tier_counts else "medium"

        # Collect doc_ids that need expansion
        doc_chunk_map: dict[str, set[int]] = {}
        existing = set()
        for c in chunks:
            key = (c.metadata.doc_id, c.metadata.chunk_index)
            existing.add(key)
            # Dedicated figure chunks already carry their preceding/following
            # paragraphs. Their synthetic index is not a body-text neighbor.
            if c.metadata.content_type == "figure":
                continue
            doc_chunk_map.setdefault(c.metadata.doc_id, set()).add(c.metadata.chunk_index)

        # Calculate needed neighbor indexes
        needed_by_doc: dict[str, set[int]] = {}
        for doc_id, indexes in doc_chunk_map.items():
            for idx in indexes:
                for offset in range(-window, window + 1):
                    neighbor = idx + offset
                    if neighbor >= 0 and (doc_id, neighbor) not in existing:
                        needed_by_doc.setdefault(doc_id, set()).add(neighbor)

        if not needed_by_doc:
            return chunks

        # Batch fetch per document
        new_chunks = []
        for doc_id, needed_indexes in needed_by_doc.items():
            idx_list = ", ".join(str(i) for i in needed_indexes)
            try:
                results = (
                    self.table.search()
                    .where(f"doc_id = '{doc_id}' AND chunk_index IN ({idx_list}) AND chunk_size_tier = '{dominant_tier}'")
                    .limit(len(needed_indexes))
                    .to_list()
                )
                for row in results:
                    meta = ChunkMetadata(
                        doc_id=row["doc_id"], filename=row["filename"],
                        doc_type=row["doc_type"], chunk_index=row["chunk_index"],
                        start_char=row.get("start_char", 0), acl_groups=row["acl_groups"],
                        category=row.get("category", ""), page=row.get("page"), page_end=row.get("page_end"),
                        speaker=row.get("speaker"), utterance_type=row.get("utterance_type"),
                        content_type=row.get("content_type") or "text",
                        figure_id=row.get("figure_id"), figure_kind=row.get("figure_kind"),
                        body_index=row.get("body_index"), section_title=row.get("section_title"),
                        caption=row.get("caption"), source_locator=row.get("source_locator"),
                        slide=row.get("slide"),
                section_id=row.get("section_id") or "", section_path=row.get("section_path") or "",
                evidence_role=row.get("evidence_role") or "",
                    )
                    new_chunks.append(RetrievedChunk(text=row["text"], score=0.4, metadata=meta))
            except Exception as e:
                logger.debug(f"Window expansion for {doc_id}: {e}")

        if new_chunks:
            logger.info(f"Window expansion: added {len(new_chunks)} neighbor chunks")

        all_chunks = chunks + new_chunks
        all_chunks.sort(key=lambda c: (c.metadata.doc_id, c.metadata.chunk_index))
        return all_chunks

    def expand_figure_source_pages(self, chunks, user_groups, doc_ids, max_chars=16000):
        """Recover original prose around PDF figure hits for technical answers.

        Generated figure descriptions can win semantic ranking; their synthetic
        chunk indexes cannot locate neighboring original passages. Use source
        page numbers instead, retaining ACL and selected-edition scope.
        """
        from src.agent.state import chunk_key
        from src.agent.quote_support import primary_text
        allowed = set(doc_ids or [])
        result = [c for c in chunks if c.metadata.doc_id in allowed]
        if not user_groups or not allowed:
            return result
        seen = {chunk_key(c) for c in result}
        anchors = {}
        for c in sorted(result, key=lambda c: -c.score):
            m = c.metadata
            if m.doc_type == 'pdf' and m.content_type == 'figure' and m.page is not None:
                anchors.setdefault((m.doc_id, m.page), c.score)
        remaining = max_chars
        for (doc_id, page), score in list(anchors.items())[:3]:
            where = self._build_filter(user_groups, tier='medium', doc_ids=[doc_id])
            where += f" AND content_type = 'text' AND page >= {max(1, page-1)} AND page <= {page+2}"
            rows = self.table.search().where(where).limit(64).to_list()
            candidates = sorted(self._results_to_chunks(rows),
                key=lambda c: (abs((c.metadata.page or page)-page), (c.metadata.page or page) < page, c.metadata.chunk_index))
            for c in candidates:
                body = re.sub(r'^Section:[^\n]+\n*', '', primary_text(c.text)).strip()
                if chunk_key(c) in seen or len(c.text) > remaining or not re.search(r'[A-Za-z]{2}', body):
                    continue
                remaining -= len(c.text)
                c.score = score
                seen.add(chunk_key(c)); result.append(c)
        return result

    def expand_sections(self, chunks, user_groups, doc_ids, max_chars=16000):
        """Bounded containing-section expansion with ACL/doc scope applied on every read."""
        from src.agent.state import chunk_key
        allowed = set(doc_ids or [])
        result = [c for c in chunks if c.metadata.doc_id in allowed]
        seen = {chunk_key(c) for c in result}
        sections = list(dict.fromkeys((c.metadata.doc_id, c.metadata.section_id,
            c.metadata.chunk_size_tier) for c in result if c.metadata.section_id))[:6]
        remaining = max_chars
        for doc_id, section, tier in sections:
            where = self._build_filter(user_groups, tier=tier, doc_ids=[doc_id])
            where += " AND section_id = '" + section.replace("'", "''") + "'"
            rows = self.table.search().where(where).limit(128).to_list()
            for chunk in sorted(self._results_to_chunks(rows), key=lambda c: c.metadata.chunk_index):
                if chunk_key(chunk) in seen or len(chunk.text) > remaining:
                    continue
                remaining -= len(chunk.text)
                chunk.score = max((c.score for c in result if c.metadata.doc_id == doc_id), default=.4)
                seen.add(chunk_key(chunk)); result.append(chunk)
        return result

    def delete_by_doc_id(self, doc_id: str) -> None:
        """Delete all chunks for a given document."""
        self.table.delete(f"doc_id = '{doc_id}'")

    def replace_document(self, doc_id: str, staged_id: str, groups: list[str], category: str) -> None:
        """Swap a document's passages for those stored under ``staged_id``, in one step.

        A search finds either all of the earlier passages or all of the new ones.
        """
        def of(value):
            return "doc_id = '" + value.replace("'", "''") + "'"
        schema = self.table.schema
        rows = self.table.search().where(of(staged_id)).select(schema.names).limit(None).to_arrow().select(schema.names)
        if not set(rows["chunk_size_tier"].to_pylist()) - {"summary"}:
            raise ValueError("No text was found in it.")
        for name, value in (("doc_id", doc_id), ("acl_groups", list(groups)), ("category", category)):
            kind = schema.field(name).type
            rows = rows.set_column(schema.names.index(name), schema.field(name), pa.array([value] * len(rows), kind))
        (self.table.merge_insert("id").when_matched_update_all()
         .when_not_matched_by_source_delete(of(doc_id)).execute(rows))

    def optimize(self) -> None:
        """Compact files and clean up old versions."""
        from datetime import timedelta
        self.table.compact_files()
        self.table.cleanup_old_versions(older_than=timedelta(days=1))
