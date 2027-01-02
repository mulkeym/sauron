import json
from pathlib import Path
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from src.api.models import DeleteDocumentResponse, DatasetInfo, DocumentInfo, IngestResponse
from src.auth.dependencies import require_auth
from src.auth.models import UserContext
from src.db.metadata import MetadataStore
from src.ingestion.pipeline import ingest_document
from src.ingestion.uploads import save_upload
from src.ingestion.isolation import ExtractionWorkerError
from src.retrieval.vector_store import VectorStore

router = APIRouter(prefix="/api/v1", tags=["ingestion"])
_vector_store = None
_metadata_store = None

def get_vector_store():
    global _vector_store
    if _vector_store is None:
        _vector_store = VectorStore()
    return _vector_store

def get_metadata_store():
    global _metadata_store
    if _metadata_store is None:
        _metadata_store = MetadataStore()
    return _metadata_store

from src.db.schema_registry import SchemaRegistry
from src.db.hint_store import HintStore

_schema_registry = None

def get_schema_registry():
    global _schema_registry
    if _schema_registry is None:
        _schema_registry = SchemaRegistry()
    return _schema_registry

_hint_store = None

def get_hint_store():
    global _hint_store
    if _hint_store is None:
        _hint_store = HintStore()
    return _hint_store

async def _resolve_ingest_groups(
    acl_groups: str,
    dataset_id: int,
    user: UserContext,
) -> tuple[list[str], list[str] | None]:
    """The groups of a new document: those of its dataset, which has to be one that the caller manages.
    A caller with ALL groups may choose others, or no dataset. Also says which come from the
    dataset, so that the document follows it later."""
    from src.datasets.access import manages, reads
    from src.datasets.everyone import REFUSED, meant, without_open
    from src.datasets.service import inherited_groups
    try:
        groups = json.loads(acl_groups) if acl_groups else []
    except json.JSONDecodeError:
        groups = [g.strip() for g in acl_groups.split(",") if g.strip()]
    if not isinstance(groups, list):
        groups = []
    groups = [str(g) for g in groups if g]
    dataset = await get_metadata_store().get_dataset(dataset_id) if dataset_id else None
    inherited = inherited_groups(dataset, groups)
    if inherited is None and meant(groups):
        raise HTTPException(422, REFUSED)
    if "ALL" not in user.groups:
        if not dataset_id:
            raise HTTPException(422, "Choose the dataset for this file (dataset_id). GET /api/v1/datasets lists yours.")
        if dataset is None or not reads(dataset, user.groups):
            raise HTTPException(404, "Dataset not found")
        if not manages(dataset, user.groups):
            raise HTTPException(403, "You can read this dataset, but not change it. That takes one of its managing groups.")
        if inherited is None:
            raise HTTPException(403, "Only an administrator can give a file other groups than its dataset has.")
    return groups or inherited or without_open(user.groups), inherited


@router.post("/ingest", response_model=IngestResponse)
async def ingest_file(
    file: UploadFile = File(...),
    acl_groups: str = Form(default="[]"),
    category: str = Form(default=""),
    dataset_id: int = Form(default=0),
    user: UserContext = Depends(require_auth),
):
    from src.retrieval import index_model
    groups, inherited = await _resolve_ingest_groups(acl_groups, dataset_id, user)
    tmp_path = await save_upload(file)
    try:
        with index_model.file():
            result = await ingest_document(
                file_path=tmp_path,
                acl_groups=groups,
                uploaded_by=user.username,
                vector_store=get_vector_store(),
                metadata_store=get_metadata_store(),
                category=category,
                original_filename=file.filename,
                dataset_id=dataset_id or None, inherited_groups=inherited,
            )
    except ExtractionWorkerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)
    return IngestResponse(doc_id=result.doc_id, filename=result.filename, doc_type=result.doc_type, chunk_count=result.chunk_count)

@router.post("/ingest/async", response_model=dict)
async def ingest_file_async(
    file: UploadFile = File(...),
    acl_groups: str = Form(default="[]"),
    category: str = Form(default=""),
    dataset_id: int = Form(default=0),
    auto_categorize: str = Form(default="true"),
    user: UserContext = Depends(require_auth),
):
    """Queue a document for async ingestion. Returns immediately with a job_id."""
    from src.ingestion.queue import ingest_queue
    groups, inherited = await _resolve_ingest_groups(acl_groups, dataset_id, user)
    tmp_path = await save_upload(file)
    await ingest_queue.start_worker(get_vector_store(), get_metadata_store())
    job_id = await ingest_queue.submit(
        get_metadata_store(), filename=file.filename, file_path=str(tmp_path), size=tmp_path.stat().st_size,
        acl_groups=groups, uploaded_by=user.username, reader_groups=list(user.groups),
        category=category, dataset_id=dataset_id or 0,
        auto_categorize=auto_categorize == "true", inherited_groups=inherited,
    )
    return {"job_id": job_id, "status": "queued", "filename": file.filename, "dataset_id": dataset_id or 0}


def _job_status(job) -> dict:
    return {
        "job_id": job.job_id,
        "filename": job.filename,
        "status": job.step,
        "progress": job.progress,
        "doc_id": job.doc_id or None,
        "chunk_count": job.chunk_count,
        "error": job.error or None,
        "warnings": job.warnings,
    }


async def _visible_jobs(user: UserContext, jobs) -> list:
    """The uploads this person may know about: their own, and those they can use the document of.
    While a document loads, that depends on the groups it would get if it were done now."""
    from src.datasets.service import groups_now
    from src.ingestion.queue import IngestStep
    store = get_metadata_store()
    docs = {d.doc_id for d in await store.list_documents()}
    usable = {d.doc_id for d in await store.list_documents(user_groups=user.groups)}
    datasets = {}

    async def may_see(job) -> bool:
        if job.uploaded_by == user.username or job.doc_id in usable:
            return True
        if job.doc_id in docs or job.step == IngestStep.COMPLETE:  # not theirs, or deleted since
            return False
        if job.dataset_id and job.dataset_id not in datasets:
            datasets[job.dataset_id] = await store.get_dataset(job.dataset_id)
        dataset = datasets.get(job.dataset_id)
        if dataset is not None and not dataset.active:
            return False
        groups = groups_now(dataset, job.acl_groups, job.inherited_groups)
        return "ALL" in user.groups or bool(set(user.groups).intersection(groups))
    return [job for job in jobs if await may_see(job)]


@router.get("/ingest/status/{job_id}", response_model=dict)
async def ingest_status(job_id: str, user: UserContext = Depends(require_auth)):
    """The status of an upload. One the caller may not know about answers as if it didn't exist."""
    from src.ingestion.queue import ingest_queue
    job = ingest_queue.get_job(job_id)
    if not job or not await _visible_jobs(user, [job]):
        return {"error": "Job not found"}
    return _job_status(job)


@router.get("/ingest/queue", response_model=list)
async def ingest_queue_list(user: UserContext = Depends(require_auth)):
    """The uploads that the caller may know about, and their status."""
    from src.ingestion.queue import ingest_queue
    return [_job_status(job) for job in await _visible_jobs(user, ingest_queue.list_jobs())]


@router.get("/documents", response_model=list[DocumentInfo])
async def list_documents(user: UserContext = Depends(require_auth)):
    store = get_metadata_store()
    docs = await store.list_documents(user_groups=user.groups)
    return [
        DocumentInfo(
            doc_id=d.doc_id,
            filename=d.filename,
            doc_type=d.doc_type,
            category=d.category,
            acl_groups=d.acl_groups,
            chunk_count=d.chunk_count,
            dataset_id=getattr(d, "dataset_id", 0) or 0,
            summary=getattr(d, "summary", "") or "",
        )
        for d in docs
    ]


@router.delete("/documents/{doc_id}", response_model=DeleteDocumentResponse)
async def delete_document(doc_id: str, user: UserContext = Depends(require_auth)):
    """Delete a document of a dataset that the caller manages, with everything read from it."""
    store = get_metadata_store()
    doc = await store.get_document(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.dataset_id in await store.off_dataset_ids():
        raise HTTPException(status_code=404, detail="Document not found")

    from src.datasets.access import manages, sees
    from src.datasets.removal import delete_document as remove
    if not sees(doc, user.groups):
        raise HTTPException(status_code=403, detail="Not authorized to delete this document")
    if "ALL" not in user.groups:
        dataset = await store.get_dataset(doc.dataset_id) if doc.dataset_id else None
        if dataset is None or not manages(dataset, user.groups):
            raise HTTPException(403, "You can read this document, but not delete it. That takes a managing group of its dataset.")

    # The graph is cleaned up before a deletion counts as successful.
    filename = await remove(store, get_vector_store(), get_schema_registry(), doc_id, user.username)
    return DeleteDocumentResponse(doc_id=doc_id, filename=filename)


@router.get("/datasets", response_model=list[DatasetInfo])
async def list_datasets(user: UserContext = Depends(require_auth)):
    """The datasets that the caller can read, and whether they may change their files."""
    from src.datasets.access import manages, reads
    datasets = [d for d in await get_metadata_store().list_datasets(active_only=True) if reads(d, user.groups)]
    return [
        DatasetInfo(
            id=d.id,
            name=d.name,
            slug=d.slug,
            description=d.description or "",
            default_acl_groups=list(d.default_acl_groups or []),
            active=bool(d.active),
            can_manage=manages(d, user.groups),
        )
        for d in datasets
    ]
