"""Step 3.3: indexer, background pipeline, job recovery and cache invalidation (offline)."""

import asyncio
import hashlib
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from qdrant_client import QdrantClient, models

from common import embeddings, vectorstore
from ingestion_service import cache_client, indexer, pipeline
from ingestion_service import config as ingestion_config
from ingestion_service import db as ingestion_db
from ingestion_service.chunker import build_chunks
from ingestion_service.models import Base, Document, DocumentStatus, IngestionJob, JobStatus
from ingestion_service.parsers import extension, parse
from tests.conftest import TEST_INTERNAL_TOKEN, make_pdf

TENANT_A = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_B = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")

MANUAL = b"""# X200 Wireless Headphones: User Manual

## Battery
The battery lasts about 30 hours with ANC on and 40 hours with ANC off.
A full charge over USB-C takes 90 minutes; a 10-minute quick charge gives 5 hours of playback.

## Connectivity
Bluetooth 5.3 is supported, with AAC and LDAC codecs.
Multipoint lets the X200 stay connected to two devices at the same time.

## Warranty
The X200 comes with a two-year limited warranty covering manufacturing defects.
Water damage and lost ear cushions are not covered.
"""


def _sync_url(async_url: str) -> str:
    return async_url.replace("sqlite+aiosqlite://", "sqlite://", 1)


@pytest.fixture
def pipeline_env(
    monkeypatch: pytest.MonkeyPatch, sqlite_url: str, qdrant_mem: QdrantClient, fake_embeddings: Any
) -> Iterator[list[uuid.UUID]]:
    """SQLite + in-memory Qdrant + fake models; cache invalidation calls are recorded, not sent."""
    monkeypatch.setenv("DATABASE_URL", sqlite_url)
    ingestion_config.get_settings.cache_clear()
    ingestion_db.reset_engine()
    engine = sa.create_engine(_sync_url(sqlite_url))
    Base.metadata.create_all(engine)
    engine.dispose()

    invalidated: list[uuid.UUID] = []

    async def record(tenant_id: uuid.UUID) -> None:
        invalidated.append(tenant_id)

    monkeypatch.setattr(cache_client, "invalidate_tenant_cache", record)
    yield invalidated
    ingestion_db.reset_engine()
    ingestion_config.get_settings.cache_clear()


async def _new_document(tenant: uuid.UUID, filename: str, data: bytes) -> tuple[uuid.UUID, uuid.UUID]:
    async with ingestion_db.get_sessionmaker()() as s:
        doc = Document(
            tenant_id=tenant,
            content_hash=hashlib.sha256(data).hexdigest(),
            filename=filename,
            file_type=extension(filename) or "bin",
            size_bytes=len(data),
            uploaded_by=uuid.uuid4(),
        )
        s.add(doc)
        await s.flush()
        job = IngestionJob(tenant_id=tenant, document_id=doc.id)
        s.add(job)
        await s.commit()
        return doc.id, job.id


async def _new_job(tenant: uuid.UUID, doc_id: uuid.UUID, status: JobStatus = JobStatus.queued) -> uuid.UUID:
    async with ingestion_db.get_sessionmaker()() as s:
        job = IngestionJob(tenant_id=tenant, document_id=doc_id, status=status)
        s.add(job)
        await s.commit()
        return job.id


async def _get(model: type, row_id: uuid.UUID) -> Any:
    async with ingestion_db.get_sessionmaker()() as s:
        return await s.get(model, row_id)


def _points(mem: QdrantClient, doc_id: uuid.UUID) -> list[models.Record]:
    records, _ = mem.scroll(
        "documents",
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=str(doc_id)))]
        ),
        limit=1000,
        with_payload=True,
    )
    return sorted(records, key=lambda r: r.payload["chunk_index"])  # type: ignore[index]


async def _ingest(tenant: uuid.UUID, filename: str, data: bytes) -> tuple[uuid.UUID, uuid.UUID]:
    doc_id, job_id = await _new_document(tenant, filename, data)
    await pipeline.process_job(job_id, tenant, doc_id, filename, data)
    return doc_id, job_id


# ---------- happy path ----------


async def test_document_reaches_ready(pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient) -> None:
    doc_id, job_id = await _ingest(TENANT_A, "manual.md", MANUAL)
    expected = len(build_chunks(parse("manual.md", MANUAL), "manual.md", 900, 150))

    doc = await _get(Document, doc_id)
    job = await _get(IngestionJob, job_id)
    assert doc.status == DocumentStatus.ready and doc.error is None
    assert doc.chunk_count == expected == len(_points(qdrant_mem, doc_id)) > 0
    assert doc.pages is None  # Markdown has no pages
    assert job.status == JobStatus.done and job.total_chunks == expected and job.error is None
    assert job.started_at is not None and job.finished_at is not None and job.duration_ms >= 0
    assert pipeline_env == [TENANT_A]  # the tenant's semantic cache is invalidated once


async def test_points_carry_tenant_and_full_payload(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient
) -> None:
    doc_id, _ = await _ingest(TENANT_A, "manual.md", MANUAL)
    points = _points(qdrant_mem, doc_id)
    assert points
    for i, p in enumerate(points):
        assert set(p.payload) == {  # type: ignore[arg-type]
            "tenant_id",
            "doc_id",
            "source",
            "chunk_index",
            "page",
            "heading",
            "text",
            "embed_text",
        }
        assert p.payload["tenant_id"] == str(TENANT_A)  # type: ignore[index]
        assert p.payload["doc_id"] == str(doc_id) and p.payload["source"] == "manual.md"  # type: ignore[index]
        assert p.payload["chunk_index"] == i  # type: ignore[index]
        assert str(p.id) == vectorstore.chunk_point_id(str(doc_id), i)
        assert p.payload["embed_text"].startswith("[manual.md")  # type: ignore[index]
        assert p.payload["embed_text"].endswith(p.payload["text"])  # type: ignore[index]
    headings = {p.payload["heading"] for p in points}  # type: ignore[index]
    assert "X200 Wireless Headphones: User Manual › Warranty" in headings


async def test_pdf_pages_are_recorded(pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient) -> None:
    data = make_pdf(["Page one explains the battery life in detail.", "Page two covers the warranty terms."])
    doc_id, _ = await _ingest(TENANT_A, "manual.pdf", data)
    doc = await _get(Document, doc_id)
    assert doc.status == DocumentStatus.ready and doc.pages == 2
    assert [p.payload["page"] for p in _points(qdrant_mem, doc_id)] == [1, 2]  # type: ignore[index]


async def test_reprocessing_same_document_keeps_point_count(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient
) -> None:
    doc_id, _ = await _ingest(TENANT_A, "manual.md", MANUAL)
    first = len(_points(qdrant_mem, doc_id))
    job2 = await _new_job(TENANT_A, doc_id)
    await pipeline.process_job(job2, TENANT_A, doc_id, "manual.md", MANUAL)
    assert len(_points(qdrant_mem, doc_id)) == first
    assert qdrant_mem.count("documents", exact=True).count == first

    # a shorter new version must not leave stale tail chunks behind
    job3 = await _new_job(TENANT_A, doc_id)
    short = b"# Only\nA single short section that is long enough to keep."
    await pipeline.process_job(job3, TENANT_A, doc_id, "manual.md", short)
    assert len(_points(qdrant_mem, doc_id)) == 1
    assert (await _get(Document, doc_id)).chunk_count == 1


# ---------- failures ----------


async def test_whitespace_only_file_fails_with_helpful_error(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient
) -> None:
    doc_id, job_id = await _ingest(TENANT_A, "blank.txt", b"   \n\n\t  \n")
    job, doc = await _get(IngestionJob, job_id), await _get(Document, doc_id)
    assert job.status == JobStatus.failed and "No extractable text" in job.error
    assert doc.status == DocumentStatus.failed and doc.error == job.error
    assert job.finished_at is not None and job.duration_ms is not None
    assert _points(qdrant_mem, doc_id) == []
    assert pipeline_env == []  # nothing changed, so no cache invalidation


@pytest.mark.parametrize(
    ("filename", "data", "message"),
    [
        ("photo.png", b"\x89PNG....", "unsupported file type"),
        ("broken.pdf", b"%PDF-1.4 not really a pdf", "PDF"),
        ("broken.docx", b"not a zip", "DOCX"),
    ],
)
async def test_bad_files_fail_cleanly(
    pipeline_env: list[uuid.UUID], filename: str, data: bytes, message: str
) -> None:
    doc_id, job_id = await _ingest(TENANT_A, filename, data)
    job = await _get(IngestionJob, job_id)
    assert job.status == JobStatus.failed and message in job.error
    assert (await _get(Document, doc_id)).status == DocumentStatus.failed


async def test_failure_after_indexing_removes_vectors(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = indexer.index_chunks

    def index_then_crash(*args: Any) -> int:
        real(*args)
        raise RuntimeError("disk full")

    monkeypatch.setattr(indexer, "index_chunks", index_then_crash)
    doc_id, job_id = await _ingest(TENANT_A, "manual.md", MANUAL)
    assert (await _get(IngestionJob, job_id)).error == "disk full"
    doc = await _get(Document, doc_id)
    assert doc.status == DocumentStatus.failed and doc.chunk_count == 0
    assert _points(qdrant_mem, doc_id) == [], "a failed document must not stay searchable"


# ---------- deletion while processing, tenant scoping ----------


async def test_document_deleted_midway_leaves_no_points(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient, monkeypatch: pytest.MonkeyPatch, sqlite_url: str
) -> None:
    real = indexer.index_chunks

    def index_then_user_deletes(tenant_id: str, doc_id: str, *rest: Any) -> int:
        n = real(tenant_id, doc_id, *rest)
        engine = sa.create_engine(_sync_url(sqlite_url))  # the DELETE /documents/{id} request lands now
        with engine.begin() as conn:
            conn.execute(sa.delete(IngestionJob).where(IngestionJob.document_id == uuid.UUID(doc_id)))
            conn.execute(sa.delete(Document).where(Document.id == uuid.UUID(doc_id)))
        engine.dispose()
        return n

    monkeypatch.setattr(indexer, "index_chunks", index_then_user_deletes)
    doc_id, _ = await _ingest(TENANT_A, "manual.md", MANUAL)
    assert await _get(Document, doc_id) is None
    assert _points(qdrant_mem, doc_id) == []
    assert pipeline_env == []


async def test_job_with_wrong_tenant_never_touches_the_document(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient
) -> None:
    doc_id, job_id = await _new_document(TENANT_A, "manual.md", MANUAL)
    await pipeline.process_job(job_id, TENANT_B, doc_id, "manual.md", MANUAL)
    doc = await _get(Document, doc_id)
    assert doc.status == DocumentStatus.processing and doc.chunk_count == 0  # A's row untouched
    assert _points(qdrant_mem, doc_id) == []  # B's stray points were cleaned up


async def test_two_tenants_same_file_are_separate(
    pipeline_env: list[uuid.UUID], qdrant_mem: QdrantClient
) -> None:
    doc_a, _ = await _ingest(TENANT_A, "manual.md", MANUAL)
    doc_b, _ = await _ingest(TENANT_B, "manual.md", MANUAL)
    assert {p.payload["tenant_id"] for p in _points(qdrant_mem, doc_a)} == {str(TENANT_A)}  # type: ignore[index]
    assert {p.payload["tenant_id"] for p in _points(qdrant_mem, doc_b)} == {str(TENANT_B)}  # type: ignore[index]
    indexer.delete_document_vectors(str(TENANT_B), str(doc_a))  # wrong tenant: deletes nothing
    assert len(_points(qdrant_mem, doc_a)) == vectorstore.count_doc_points(str(TENANT_A), str(doc_a)) > 0


# ---------- recovery after a restart ----------


async def test_recover_interrupted_jobs(pipeline_env: list[uuid.UUID]) -> None:
    stuck = {}
    for status in (JobStatus.queued, JobStatus.parsing, JobStatus.embedding, JobStatus.indexing):
        doc_id, job_id = await _new_document(TENANT_A, f"{status}.md", status.value.encode())
        await _set_job(job_id, status)
        stuck[job_id] = doc_id
    done_doc, done_job = await _new_document(TENANT_A, "done.md", b"done")
    await _set_job(done_job, JobStatus.done)
    await _set_doc(done_doc, DocumentStatus.ready)
    # finished jobs and ready documents (in any tenant) must not be touched
    ready_doc = await _new_document(TENANT_B, "ready.md", b"ready")
    await _set_doc(ready_doc[0], DocumentStatus.ready)
    await _set_job(ready_doc[1], JobStatus.done)

    assert await pipeline.recover_interrupted_jobs() == 4

    for job_id, doc_id in stuck.items():
        job, doc = await _get(IngestionJob, job_id), await _get(Document, doc_id)
        assert job.status == JobStatus.failed and "interrupted by a service restart" in job.error
        assert job.finished_at is not None
        assert doc.status == DocumentStatus.failed and "please upload again" in doc.error
    assert (await _get(IngestionJob, done_job)).status == JobStatus.done
    assert (await _get(Document, done_doc)).status == DocumentStatus.ready
    assert (await _get(Document, ready_doc[0])).status == DocumentStatus.ready
    assert await pipeline.recover_interrupted_jobs() == 0  # idempotent


async def _set_job(job_id: uuid.UUID, status: JobStatus) -> None:
    async with ingestion_db.get_sessionmaker()() as s:
        await s.execute(sa.update(IngestionJob).where(IngestionJob.id == job_id).values(status=status))
        await s.commit()


async def _set_doc(doc_id: uuid.UUID, status: DocumentStatus) -> None:
    async with ingestion_db.get_sessionmaker()() as s:
        await s.execute(sa.update(Document).where(Document.id == doc_id).values(status=status))
        await s.commit()


# ---------- concurrency limit ----------


async def test_concurrency_limit(
    pipeline_env: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch, fake_embeddings: Any
) -> None:
    monkeypatch.setenv("INGESTION_CONCURRENCY", "1")
    ingestion_config.get_settings.cache_clear()
    monkeypatch.setattr(pipeline, "_semaphore", None)
    lock, state = threading.Lock(), {"now": 0, "max": 0}
    real = embeddings.embed_passages

    def slow_embed(texts: list[str]) -> Any:
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return real(texts)

    monkeypatch.setattr(embeddings, "embed_passages", slow_embed)
    docs = [await _new_document(TENANT_A, f"d{i}.md", MANUAL + str(i).encode()) for i in range(3)]
    await asyncio.gather(
        *(pipeline.process_job(j, TENANT_A, d, f"d{i}.md", MANUAL) for i, (d, j) in enumerate(docs))
    )
    assert state["max"] == 1, "two jobs embedded at the same time despite INGESTION_CONCURRENCY=1"
    statuses = [(await _get(Document, d)).status for d, _ in docs]
    assert statuses == [DocumentStatus.ready] * 3


# ---------- cache_client ----------


async def test_invalidate_posts_to_retrieval_with_internal_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///unused.db")
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval.test:8002/")
    ingestion_config.get_settings.cache_clear()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"deleted": 3})

    monkeypatch.setattr(cache_client, "_transport", httpx.MockTransport(handler))
    await cache_client.invalidate_tenant_cache(TENANT_A)
    (req,) = seen
    assert str(req.url) == "http://retrieval.test:8002/internal/cache/invalidate"
    assert req.headers["X-Internal-Token"] == TEST_INTERNAL_TOKEN
    assert req.read() == b'{"tenant_id":"' + str(TENANT_A).encode() + b'"}'
    ingestion_config.get_settings.cache_clear()


@pytest.mark.parametrize("failure", ["http_500", "connection_error"])
async def test_invalidate_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///unused.db")
    ingestion_config.get_settings.cache_clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "connection_error":
            raise httpx.ConnectError("retrieval is down", request=request)
        return httpx.Response(500, text="boom")

    monkeypatch.setattr(cache_client, "_transport", httpx.MockTransport(handler))
    with caplog.at_level(logging.WARNING, logger="ingestion_service.cache_client"):
        await cache_client.invalidate_tenant_cache(TENANT_A)  # must not raise
    assert any("cache invalidation" in r.getMessage() for r in caplog.records)
    assert TEST_INTERNAL_TOKEN not in caplog.text
    ingestion_config.get_settings.cache_clear()
