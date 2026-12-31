from __future__ import annotations
from typing import Optional, Literal
from pydantic import BaseModel, Field

class LoginRequest(BaseModel):
    username: str
    password: str
    groups: list[str] = []

class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"

class IngestResponse(BaseModel):
    doc_id: str
    filename: str
    doc_type: str
    chunk_count: int

class DocumentInfo(BaseModel):
    doc_id: str
    filename: str
    doc_type: str
    category: str
    acl_groups: list[str]
    chunk_count: int
    dataset_id: int = 0
    # LLM-generated document summary from ingest (empty if not yet extracted)
    summary: str = ""


class DeleteDocumentResponse(BaseModel):
    doc_id: str
    filename: str
    status: str = "deleted"


class DatasetInfo(BaseModel):
    id: int
    name: str
    slug: str
    description: str = ""
    default_acl_groups: list[str] = []
    active: bool = True
    can_manage: bool = False  # whether the caller may add and delete its files

class ConversationTurn(BaseModel):
    role: Literal['user', 'assistant']
    content: str = Field(max_length=4000)


class QueryRequest(BaseModel):
    conversation: list[ConversationTurn] = Field(default_factory=list, max_length=8)
    question: str
    # When true, skip query-cache lookup (still may store a fresh result after the run).
    skip_cache: bool = False

class CitationResponse(BaseModel):
    display_label: str = ""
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
    evidence_id: str = ""
    source_kind: str = "document"
    source_locator: str | None = None
    start_char: int | None = None
    end_char: int | None = None
    chunk_size_tier: str = ""
    figure_id: str | None = None
    section_title: str | None = None
    caption: str | None = None
    slide: int | None = None

class QueryResponse(BaseModel):
    warnings: list[str] = []
    answer: str
    citations: list[CitationResponse]
    images: list[dict] = []
    cached: bool = False
    cached_query: str | None = None

class AsyncQuerySubmitResponse(BaseModel):
    token: str
    status: str

class AsyncQueryStatusResponse(BaseModel):
    warnings: list[str] = []
    token: str
    status: str
    step: str
    steps: list[dict] = []                 # timeline: [{"step": label, "at": elapsed_s}, ...]
    classification: dict | None = None     # classify detail: query_type, reason, sub_tasks, strategy_memory
    answer: str | None = None
    citations: list[CitationResponse] = []
    images: list[dict] = []
    cached: bool = False
    cached_query: str | None = None
    error: str | None = None
    created_at: float
    completed_at: float | None = None
