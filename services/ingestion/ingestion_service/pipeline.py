"""Background ingestion jobs: parse -> chunk -> embed -> index, with status updates and restart recovery."""

import asyncio
import logging
import time
import uuid
from typing import Any

import anyio.to_thread
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from common import embeddings
from ingestion_service import cache_client, chunker, indexer, parsers
from ingestion_service.config import get_settings
from ingestion_service.db import get_sessionmaker
from ingestion_service.models import Document, DocumentStatus, IngestionJob, JobStatus, utcnow

log = logging.getLogger(__name__)

ACTIVE_STATUSES = (JobStatus.queued, JobStatus.parsing, JobStatus.embedding, JobStatus.indexing)
INTERRUPTED_MESSAGE = "interrupted by a service restart, please upload again"
NO_TEXT_MESSAGE = "No extractable text (scanned PDF? run OCR first)"

# Limits concurrent jobs to `ingestion_concurrency`. Created lazily, and re-created if the event loop
# changes (an asyncio.Semaphore belongs to the loop it first waits on; tests start a loop per test).
_semaphore: asyncio.Semaphore | None = None
_semaphore_loop: asyncio.AbstractEventLoop | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore, _semaphore_loop
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore_loop is not loop:
        _semaphore = asyncio.Semaphore(max(1, get_settings().ingestion_concurrency))
        _semaphore_loop = loop
    return _semaphore


async def _update_job(session: AsyncSession, job_id: uuid.UUID, **fields: Any) -> None:
    """Update one job row and commit, so pollers see progress right away."""
    await session.execute(update(IngestionJob).where(IngestionJob.id == job_id).values(**fields))
    await session.commit()


async def _record_failure(
    job_id: uuid.UUID, tenant_id: uuid.UUID, document_id: uuid.UUID, message: str, started: float
) -> None:
    """Mark the job and the document failed and drop any chunks already written (best effort)."""
    try:
        await anyio.to_thread.run_sync(indexer.delete_document_vectors, str(tenant_id), str(document_id))
    except Exception:
        log.warning("could not remove vectors of failed document", exc_info=True)
    try:
        async with get_sessionmaker()() as session:
            await session.execute(
                update(IngestionJob)
                .where(IngestionJob.id == job_id)
                .values(
                    status=JobStatus.failed,
                    error=message,
                    finished_at=utcnow(),
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
            await session.execute(
                update(Document)
                .where(Document.id == document_id, Document.tenant_id == tenant_id)
                .values(status=DocumentStatus.failed, error=message, chunk_count=0)
            )
            await session.commit()
    except Exception:
        log.exception("could not record the job failure", extra={"job_id": str(job_id)})


async def process_job(
    job_id: uuid.UUID, tenant_id: uuid.UUID, document_id: uuid.UUID, filename: str, data: bytes
) -> None:
    """Run one ingestion job (a FastAPI background task); never raises."""
    settings = get_settings()
    ids = {"job_id": str(job_id), "document_id": str(document_id), "tenant_id": str(tenant_id)}
    async with _get_semaphore():
        started = time.monotonic()
        try:
            async with get_sessionmaker()() as session:
                await _update_job(session, job_id, status=JobStatus.parsing, started_at=utcnow())
                sections = await anyio.to_thread.run_sync(parsers.parse, filename, data)
                chunks = await anyio.to_thread.run_sync(
                    chunker.build_chunks, sections, filename, settings.chunk_size, settings.chunk_overlap
                )
                if not chunks:
                    raise ValueError(NO_TEXT_MESSAGE)

                await _update_job(session, job_id, status=JobStatus.embedding, total_chunks=len(chunks))
                dense, sparse = await anyio.to_thread.run_sync(
                    embeddings.embed_passages, [c.embed_text for c in chunks]
                )

                await _update_job(session, job_id, status=JobStatus.indexing)
                n = await anyio.to_thread.run_sync(
                    indexer.index_chunks, str(tenant_id), str(document_id), filename, chunks, dense, sparse
                )

                # Lock the document row: a concurrent DELETE either finished already (row gone -> clean
                # up the points we just wrote) or waits until we commit (and then removes our points).
                exists = await session.scalar(
                    select(Document.id)
                    .where(Document.id == document_id, Document.tenant_id == tenant_id)
                    .with_for_update()
                )
                if exists is None:
                    await session.rollback()
                    await anyio.to_thread.run_sync(
                        indexer.delete_document_vectors, str(tenant_id), str(document_id)
                    )
                    log.info("document deleted during ingestion; its vectors were removed", extra=ids)
                    return

                pages = sum(1 for s in sections if s.page is not None) or None
                duration_ms = int((time.monotonic() - started) * 1000)
                await session.execute(
                    update(Document)
                    .where(Document.id == document_id, Document.tenant_id == tenant_id)
                    .values(status=DocumentStatus.ready, chunk_count=n, pages=pages, error=None)
                )
                await session.execute(
                    update(IngestionJob)
                    .where(IngestionJob.id == job_id)
                    .values(status=JobStatus.done, finished_at=utcnow(), duration_ms=duration_ms)
                )
                await session.commit()
                log.info("ingestion job done", extra={**ids, "chunks": n, "duration_ms": duration_ms})
        except Exception as exc:
            message = (str(exc) or type(exc).__name__)[:500]
            if isinstance(exc, ValueError):  # bad input (unsupported, empty, corrupt): expected
                log.warning("ingestion job failed", extra={**ids, "error": message})
            else:
                log.exception("ingestion job failed", extra=ids)
            await _record_failure(job_id, tenant_id, document_id, message, started)
            return
    await cache_client.invalidate_tenant_cache(tenant_id)


async def recover_interrupted_jobs() -> int:
    """At startup, fail jobs a restart interrupted (and their processing documents); return the count."""
    async with get_sessionmaker()() as session:
        interrupted_docs = select(IngestionJob.document_id).where(IngestionJob.status.in_(ACTIVE_STATUSES))
        await session.execute(
            update(Document)
            .where(Document.id.in_(interrupted_docs), Document.status == DocumentStatus.processing)
            .values(status=DocumentStatus.failed, error=INTERRUPTED_MESSAGE)
        )
        result = await session.execute(
            update(IngestionJob)
            .where(IngestionJob.status.in_(ACTIVE_STATUSES))
            .values(status=JobStatus.failed, error=INTERRUPTED_MESSAGE, finished_at=utcnow())
        )
        await session.commit()
    count = int(result.rowcount or 0)
    if count:
        log.warning("marked interrupted ingestion jobs as failed", extra={"jobs": count})
    return count
