"""Documents API. Every route needs a verified token, and the tenant always comes from it (I1, I4, I10)."""

import hashlib
import logging
import unicodedata
import uuid
from dataclasses import dataclass

import anyio.to_thread
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Response, UploadFile, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from common.security import Principal, get_principal, require_admin
from ingestion_service import cache_client, indexer
from ingestion_service.config import get_settings
from ingestion_service.db import get_session
from ingestion_service.models import Document, DocumentStatus, IngestionJob, JobStatus
from ingestion_service.parsers import SUPPORTED, extension
from ingestion_service.pipeline import process_job
from ingestion_service.schemas import DocumentOut, JobOut, UploadedJob, UploadResponse

log = logging.getLogger(__name__)
router = APIRouter(tags=["documents"])

READ_CHUNK = 1024 * 1024
MAX_FILENAME = 255
_CANONICAL_TYPE = {"markdown": "md"}


def safe_filename(name: str) -> str:
    """Base name only, control characters removed, at most 255 characters (extension kept), else 'upload'."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C").strip()
    if base in ("", ".", ".."):
        return "upload"
    if len(base) > MAX_FILENAME:
        ext = extension(base)
        keep = MAX_FILENAME - (len(ext) + 1 if ext else 0)
        base = f"{base[:keep]}.{ext}" if ext else base[:MAX_FILENAME]
    return base


async def read_upload_limited(file: UploadFile, max_bytes: int) -> bytes:
    """Read an upload in 1 MB chunks; 413 as soon as it exceeds max_bytes."""
    parts: list[bytes] = []
    total = 0
    while chunk := await file.read(READ_CHUNK):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"{safe_filename(file.filename or '')}: file is larger than "
                f"{max_bytes // (1024 * 1024)} MB",
            )
        parts.append(chunk)
    return b"".join(parts)


def _uuid_claim(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token") from None


async def get_tenant_document(
    session: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> Document:
    """Return the document only if it belongs to the tenant; otherwise 404, never 403 (I4)."""
    doc = await session.scalar(
        select(Document).where(Document.id == document_id, Document.tenant_id == tenant_id)
    )
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="document not found")
    return doc


@dataclass
class _Upload:
    filename: str
    file_type: str
    data: bytes
    content_hash: str


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED)
async def upload_documents(
    background_tasks: BackgroundTasks,
    # format=binary makes Swagger UI show a file picker per item (OpenAPI 3.1's contentMediaType alone
    # renders plain text boxes for a list of files)
    files: list[UploadFile] = File(..., json_schema_extra={"items": {"type": "string", "format": "binary"}}),
    principal: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> UploadResponse:
    """Accept one or more files (admins only) and queue an ingestion job for each."""
    settings = get_settings()
    tenant_id, user_id = _uuid_claim(principal.tenant_id), _uuid_claim(principal.user_id)
    max_bytes = settings.max_upload_mb * 1024 * 1024

    # 1. validate every file before touching the database: one bad file rejects the whole request
    uploads: list[_Upload] = []
    for file in files:
        filename = safe_filename(file.filename or "")
        ext = extension(filename)
        if ext not in SUPPORTED:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail=f"{filename}: unsupported file type (allowed: {', '.join(sorted(SUPPORTED))})",
            )
        data = await read_upload_limited(file, max_bytes)
        if not data:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{filename}: file is empty")
        uploads.append(
            _Upload(filename, _CANONICAL_TYPE.get(ext, ext), data, hashlib.sha256(data).hexdigest())
        )

    # 2. quota: existing documents + genuinely new contents
    hashes = {u.content_hash for u in uploads}
    existing = {
        d.content_hash: d
        for d in await session.scalars(
            select(Document).where(Document.tenant_id == tenant_id, Document.content_hash.in_(hashes))
        )
    }
    current = await session.scalar(
        select(func.count()).select_from(Document).where(Document.tenant_id == tenant_id)
    )
    new_count = len(hashes - existing.keys())
    if (current or 0) + new_count > settings.max_documents_per_tenant:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"document limit reached ({settings.max_documents_per_tenant} per organization)",
        )

    # 3. create or reuse documents and jobs
    results: list[UploadedJob] = []
    to_start: list[tuple[uuid.UUID, uuid.UUID, str, bytes]] = []
    by_hash: dict[str, UploadedJob] = {}  # the same file twice in one request -> one job
    for up in uploads:
        if up.content_hash in by_hash:
            results.append(by_hash[up.content_hash].model_copy(update={"filename": up.filename}))
            continue
        doc = existing.get(up.content_hash)
        if doc is not None and doc.status == DocumentStatus.processing:
            latest = await session.scalar(
                select(IngestionJob)
                .where(IngestionJob.document_id == doc.id, IngestionJob.tenant_id == tenant_id)
                .order_by(IngestionJob.created_at.desc())
                .limit(1)
            )
            if latest is not None and latest.status not in (JobStatus.done, JobStatus.failed):
                item = UploadedJob(job_id=latest.id, document_id=doc.id, filename=up.filename)
                by_hash[up.content_hash] = item
                results.append(item)
                continue  # already being processed: don't start a second job
        if doc is None:
            doc = Document(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                content_hash=up.content_hash,
                filename=up.filename,
                file_type=up.file_type,
                size_bytes=len(up.data),
                uploaded_by=user_id,
            )
            session.add(doc)
        else:  # same content uploaded again: re-index into the same document
            doc.status = DocumentStatus.processing
            doc.filename = up.filename
            doc.error = None
            doc.uploaded_by = user_id
        job = IngestionJob(id=uuid.uuid4(), tenant_id=tenant_id, document_id=doc.id)
        session.add(job)
        item = UploadedJob(job_id=job.id, document_id=doc.id, filename=up.filename)
        by_hash[up.content_hash] = item
        results.append(item)
        to_start.append((job.id, doc.id, up.filename, up.data))
    await session.commit()

    for job_id, doc_id, filename, data in to_start:
        background_tasks.add_task(process_job, job_id, tenant_id, doc_id, filename, data)
    log.info(
        "upload accepted",
        extra={"tenant_id": str(tenant_id), "files": len(uploads), "jobs_started": len(to_start)},
    )
    return UploadResponse(jobs=results)


@router.get("/documents")
async def list_documents(
    principal: Principal = Depends(get_principal), session: AsyncSession = Depends(get_session)
) -> list[DocumentOut]:
    """The caller's tenant's documents, newest first."""
    docs = await session.scalars(
        select(Document)
        .where(Document.tenant_id == _uuid_claim(principal.tenant_id))
        .order_by(Document.created_at.desc(), Document.filename)
    )
    return [DocumentOut.model_validate(d) for d in docs]


@router.get("/documents/{document_id}")
async def get_document(
    document_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> DocumentOut:
    """One document of the caller's tenant (404 for anyone else's)."""
    return DocumentOut.model_validate(
        await get_tenant_document(session, _uuid_claim(principal.tenant_id), document_id)
    )


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID,
    principal: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Delete a document's vectors, row and jobs (admins only), then invalidate the tenant's cache."""
    tenant_id = _uuid_claim(principal.tenant_id)
    # lock the row so a job finishing right now waits for us (see pipeline.process_job)
    locked = await session.scalar(
        select(Document.id)
        .where(Document.id == document_id, Document.tenant_id == tenant_id)
        .with_for_update()
    )
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="document not found")
    await anyio.to_thread.run_sync(indexer.delete_document_vectors, str(tenant_id), str(document_id))
    # jobs are also removed by ON DELETE CASCADE on Postgres; deleting them explicitly keeps SQLite in step
    await session.execute(
        delete(IngestionJob).where(
            IngestionJob.document_id == document_id, IngestionJob.tenant_id == tenant_id
        )
    )
    await session.execute(delete(Document).where(Document.id == document_id, Document.tenant_id == tenant_id))
    await session.commit()
    log.info("document deleted", extra={"tenant_id": str(tenant_id), "document_id": str(document_id)})
    await cache_client.invalidate_tenant_cache(tenant_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/jobs/{job_id}")
async def get_job(
    job_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> JobOut:
    """One ingestion job of the caller's tenant (404 for anyone else's)."""
    job = await session.scalar(
        select(IngestionJob).where(
            IngestionJob.id == job_id, IngestionJob.tenant_id == _uuid_claim(principal.tenant_id)
        )
    )
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    return JobOut.model_validate(job)
