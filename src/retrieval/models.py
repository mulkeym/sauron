from __future__ import annotations
from pydantic import BaseModel


class ChunkMetadata(BaseModel):
    doc_id: str
    filename: str
    doc_type: str
    chunk_index: int
    start_char: int
    acl_groups: list[str]
    category: str = ""
    chunk_size_tier: str = "medium"  # "small" (512), "medium" (1024), "large" (2048)
    page: int | None = None      # counted from 1; the first page, if there are several
    page_end: int | None = None  # the last page
    speaker: str | None = None
    utterance_type: str | None = None
    content_type: str = "text"  # "text" | "figure" | "table"
    figure_id: str | None = None
    figure_kind: str | None = None
    body_index: int | None = None
    section_title: str | None = None
    caption: str | None = None
    section_id: str = ""
    section_path: str = ""
    evidence_role: str = ""
    source_locator: str | None = None
    slide: int | None = None


class RetrievedChunk(BaseModel):
    text: str
    score: float
    metadata: ChunkMetadata
    original: str | None = None  # a stored table to show instead of ``text``, the indexed passage about one of its rows
    beside: bool = False         # not found itself, but right before or after a passage that was
    whole: bool = False          # not found itself, but part of a file that a broad question passes on as a whole


class Citation(BaseModel):
    edition: dict = {}
    source_revision: str = ""
    doc_id: str
    filename: str
    doc_type: str
    chunk_index: int
    page: int | None = None
    page_end: int | None = None
    snippet: str
    relevance: float
    source_url: str = ""
    figure_id: str | None = None
    section_title: str | None = None
    caption: str | None = None
    slide: int | None = None
    evidence_id: str = ""
    source_kind: str = "document"
    source_locator: str | None = None
    start_char: int | None = None
    end_char: int | None = None
    chunk_size_tier: str = ""
