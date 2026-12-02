"""Ingestion service API. Step 3.1: startup, health and migrations; Step 3.4 adds the documents API."""

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from common import vectorstore
from ingestion_service import cache_client
from ingestion_service import config as ingestion_config
from ingestion_service import db as ingestion_db
from ingestion_service.main import create_app
from ingestion_service.models import Base, Document, DocumentStatus, IngestionJob, JobStatus
from ingestion_service.routers.documents import safe_filename

INGESTION_DIR = Path(__file__).resolve().parents[2] / "services" / "ingestion"


def _sync_url(async_url: str) -> str:
    return async_url.replace("sqlite+aiosqlite://", "sqlite://", 1)


def _use_database(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    ingestion_config.get_settings.cache_clear()
    ingestion_db.reset_engine()


@pytest.fixture
def ingestion_env(monkeypatch: pytest.MonkeyPatch, sqlite_url: str, fake_embeddings: Any) -> Iterator[str]:
    """Fresh SQLite DB with tables, fake models, and an EMPTY in-memory Qdrant (startup must create it)."""
    _use_database(monkeypatch, sqlite_url)
    mem = QdrantClient(":memory:")
    monkeypatch.setattr(vectorstore, "client", lambda: mem)
    engine = sa.create_engine(_sync_url(sqlite_url))
    Base.metadata.create_all(engine)
    engine.dispose()
    yield sqlite_url
    mem.close()
    ingestion_db.reset_engine()
    ingestion_config.get_settings.cache_clear()


@pytest.fixture
def ingestion_client(ingestion_env: str) -> Iterator[TestClient]:
    with TestClient(create_app()) as client:
        yield client


# ---------- startup and health ----------


def test_startup_creates_chunks_collection(ingestion_client: TestClient) -> None:
    c = vectorstore.client()
    assert c.collection_exists("documents")
    params = c.get_collection("documents").config.params
    assert params.vectors["dense"].size == 64  # type: ignore[index]  (fake model dim)
    assert "sparse" in params.sparse_vectors  # type: ignore[operator]
    assert not c.collection_exists("semantic_cache")  # retrieval owns the cache collection


def test_health_ok(ingestion_client: TestClient) -> None:
    resp = ingestion_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "ok", "qdrant": "ok"}
    assert len(resp.headers["X-Request-ID"]) == 32


def test_health_reports_qdrant_down(ingestion_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    class Down:
        def get_collections(self) -> None:
            raise ConnectionError("qdrant is down")

    monkeypatch.setattr(vectorstore, "client", lambda: Down())
    resp = ingestion_client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["qdrant"] == "down" and resp.json()["db"] == "ok"


def test_health_reports_db_down(ingestion_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ingestion_service.main.ping_db", _false)
    resp = ingestion_client.get("/health")
    assert resp.status_code == 503 and resp.json()["db"] == "down"


async def _false() -> bool:
    return False


def test_startup_fails_if_qdrant_never_comes_up(ingestion_env: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def never_ready(retries: int = 30, delay: float = 2.0) -> None:
        raise RuntimeError("Qdrant unreachable after 30 attempts")

    monkeypatch.setattr(vectorstore, "wait_for_qdrant", never_ready)
    with pytest.raises(RuntimeError, match="Qdrant unreachable"), TestClient(create_app()):
        pass


def test_unhandled_error_is_generic(ingestion_env: str) -> None:
    app: FastAPI = create_app()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail that must not leak")

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/boom", headers={"X-Request-ID": "req-ing-1"})
    assert resp.status_code == 500
    assert resp.json() == {"detail": "internal error", "request_id": "req-ing-1"}
    assert "must not leak" not in resp.text


# ---------- schema ----------


def test_models_defaults_and_cascade(ingestion_env: str) -> None:
    engine = sa.create_engine(_sync_url(ingestion_env))
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        with sa.orm.Session(bind=conn) as s:
            doc = Document(
                tenant_id=uuid.uuid4(),
                content_hash="a" * 64,
                filename="m.md",
                file_type="md",
                size_bytes=10,
                uploaded_by=uuid.uuid4(),
            )
            s.add(doc)
            s.flush()
            s.add(IngestionJob(tenant_id=doc.tenant_id, document_id=doc.id))
            s.commit()
            assert doc.status == DocumentStatus.processing and doc.chunk_count == 0
            job = s.scalars(sa.select(IngestionJob)).one()
            assert job.status == JobStatus.queued
            s.delete(doc)
            s.commit()
            assert s.scalars(sa.select(IngestionJob)).all() == []  # jobs cascade with the document
    engine.dispose()


def test_same_file_twice_in_one_tenant_is_rejected(ingestion_env: str) -> None:
    engine = sa.create_engine(_sync_url(ingestion_env))
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()

    def doc(tenant: uuid.UUID) -> Document:
        return Document(
            tenant_id=tenant,
            content_hash="b" * 64,
            filename="x.txt",
            file_type="txt",
            size_bytes=1,
            uploaded_by=uuid.uuid4(),
        )

    with sa.orm.Session(engine) as s:
        s.add_all([doc(tenant_a), doc(tenant_b)])  # the same bytes in two tenants is fine
        s.commit()
        s.add(doc(tenant_a))
        with pytest.raises(sa.exc.IntegrityError):
            s.commit()
    engine.dispose()


def test_migration_matches_models(monkeypatch: pytest.MonkeyPatch, sqlite_url: str) -> None:
    """`alembic upgrade head` must produce exactly the schema the ORM models describe."""
    _use_database(monkeypatch, sqlite_url)
    cfg = Config(str(INGESTION_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(INGESTION_DIR / "migrations"))
    cfg.attributes["database_url"] = sqlite_url
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")

    engine = sa.create_engine(_sync_url(sqlite_url))
    with engine.connect() as conn:
        insp = sa.inspect(conn)
        assert {"documents", "ingestion_jobs", "alembic_version"} <= set(insp.get_table_names())
        indexes = {i["name"] for t in ("documents", "ingestion_jobs") for i in insp.get_indexes(t)}
        assert {
            "ix_documents_tenant_id",
            "ix_ingestion_jobs_tenant_id",
            "ix_ingestion_jobs_document_id",
        } <= indexes
        uniques = {u["name"] for u in insp.get_unique_constraints("documents")}
        assert "uq_documents_tenant_hash" in uniques
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models and migration differ: {diff}"

    command.downgrade(cfg, "base")
    with engine.connect() as conn:
        assert set(sa.inspect(conn).get_table_names()) == {"alembic_version"}
    engine.dispose()
    ingestion_config.get_settings.cache_clear()


# ---------- Step 3.4: documents API ----------

TENANT_A, TENANT_B = str(uuid.uuid4()), str(uuid.uuid4())
ADMIN_A, MEMBER_A, ADMIN_B = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
MANUAL = b"""# X200 Manual

## Battery
The battery lasts about 30 hours with ANC on and 40 hours with ANC off.

## Warranty
The X200 comes with a two-year limited warranty covering manufacturing defects.
"""


@pytest.fixture
def docs_client(
    ingestion_env: str, use_local_verifier: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, list[uuid.UUID]]]:
    """Ingestion app verifying test tokens; cache invalidations are recorded instead of sent."""
    invalidated: list[uuid.UUID] = []

    async def record(tenant_id: uuid.UUID) -> None:
        invalidated.append(tenant_id)

    monkeypatch.setattr(cache_client, "invalidate_tenant_cache", record)
    with TestClient(create_app()) as client:
        yield client, invalidated


@pytest.fixture
def h(make_token: Callable[..., str]) -> dict[str, dict[str, str]]:
    """Authorization headers for an admin and a member of tenant A and an admin of tenant B."""

    def bearer(tid: str, uid: str, role: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {make_token(tid, uid, role)}"}

    return {
        "admin_a": bearer(TENANT_A, ADMIN_A, "admin"),
        "member_a": bearer(TENANT_A, MEMBER_A, "member"),
        "admin_b": bearer(TENANT_B, ADMIN_B, "admin"),
    }


def _upload(client: TestClient, headers: dict[str, str], *files: tuple[str, bytes]) -> httpx.Response:
    return client.post(
        "/documents",
        files=[("files", (name, data, "application/octet-stream")) for name, data in files],
        headers=headers,
    )


def _tenant_points(tenant: str) -> list[Any]:
    records, _ = vectorstore.client().scroll(
        "documents", scroll_filter=vectorstore.tenant_filter(tenant), limit=1000, with_payload=True
    )
    return records


def test_upload_processes_document(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, invalidated = docs_client
    resp = _upload(client, h["admin_a"], ("manual.md", MANUAL))
    assert resp.status_code == 202, resp.text
    (item,) = resp.json()["jobs"]
    assert item["filename"] == "manual.md"

    # TestClient runs background tasks before returning, so the job has finished
    job = client.get(f"/jobs/{item['job_id']}", headers=h["admin_a"]).json()
    assert job["status"] == "done" and job["total_chunks"] >= 2
    doc = client.get(f"/documents/{item['document_id']}", headers=h["admin_a"]).json()
    assert doc["status"] == "ready" and doc["chunk_count"] == job["total_chunks"]
    assert doc["file_type"] == "md" and doc["size_bytes"] == len(MANUAL) and doc["uploaded_by"] == ADMIN_A
    assert "tenant_id" not in doc and "content_hash" not in doc

    points = _tenant_points(TENANT_A)
    assert len(points) == doc["chunk_count"]
    assert {p.payload["tenant_id"] for p in points} == {TENANT_A}
    assert invalidated == [uuid.UUID(TENANT_A)]


def test_multiple_files_and_duplicates_in_one_request(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    other = b"Plain text notes about pairing: hold the power button for ten seconds."
    resp = _upload(client, h["admin_a"], ("a.md", MANUAL), ("notes.txt", other), ("copy-of-a.md", MANUAL))
    jobs = resp.json()["jobs"]
    assert resp.status_code == 202 and len(jobs) == 3
    assert jobs[0]["document_id"] == jobs[2]["document_id"] and jobs[0]["job_id"] == jobs[2]["job_id"]
    assert len(client.get("/documents", headers=h["admin_a"]).json()) == 2


def test_reupload_is_idempotent(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    first = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    points_before = len(_tenant_points(TENANT_A))
    second = _upload(client, h["admin_a"], ("manual-v1.md", MANUAL)).json()["jobs"][0]
    assert second["document_id"] == first["document_id"]
    assert second["job_id"] != first["job_id"]
    docs = client.get("/documents", headers=h["admin_a"]).json()
    assert len(docs) == 1 and docs[0]["filename"] == "manual-v1.md" and docs[0]["status"] == "ready"
    assert len(_tenant_points(TENANT_A)) == points_before


def test_reupload_while_processing_returns_existing_job(
    docs_client: tuple[TestClient, list], h: dict, ingestion_env: str
) -> None:
    client, _ = docs_client
    first = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    engine = sa.create_engine(_sync_url(ingestion_env))  # pretend the job is still running
    with engine.begin() as conn:
        conn.execute(sa.update(Document).values(status=DocumentStatus.processing))
        conn.execute(sa.update(IngestionJob).values(status=JobStatus.embedding))
    engine.dispose()
    again = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    assert again["job_id"] == first["job_id"]
    engine = sa.create_engine(_sync_url(ingestion_env))
    with engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(IngestionJob)).scalar_one() == 1
    engine.dispose()


def test_member_cannot_upload_or_delete_but_can_read(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    assert _upload(client, h["member_a"], ("manual.md", MANUAL)).status_code == 403
    item = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    assert client.delete(f"/documents/{item['document_id']}", headers=h["member_a"]).status_code == 403
    assert client.get("/documents", headers=h["member_a"]).status_code == 200
    assert client.get(f"/documents/{item['document_id']}", headers=h["member_a"]).status_code == 200
    assert client.get(f"/jobs/{item['job_id']}", headers=h["member_a"]).status_code == 200


def test_routes_require_token(docs_client: tuple[TestClient, list]) -> None:
    client, _ = docs_client
    assert client.get("/documents").status_code == 401
    assert _upload(client, {}, ("manual.md", MANUAL)).status_code == 401
    assert client.get(f"/jobs/{uuid.uuid4()}").status_code == 401


@pytest.mark.parametrize(
    ("name", "data", "code"),
    [
        ("photo.png", b"\x89PNG", 415),
        ("legacy.doc", b"old word", 415),
        ("noext", b"text", 415),
        ("empty.md", b"", 400),
    ],
)
def test_upload_validation(
    docs_client: tuple[TestClient, list], h: dict, name: str, data: bytes, code: int
) -> None:
    client, _ = docs_client
    assert _upload(client, h["admin_a"], (name, data)).status_code == code


def test_too_large_is_413(
    docs_client: tuple[TestClient, list], h: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = docs_client
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    ingestion_config.get_settings.cache_clear()
    resp = _upload(client, h["admin_a"], ("big.txt", b"a" * (1024 * 1024 + 1)))
    assert resp.status_code == 413
    assert _upload(client, h["admin_a"], ("ok.txt", b"word " * 200_000)).status_code == 202  # 1,000,000 bytes


def test_one_bad_file_rejects_the_whole_request(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    resp = _upload(client, h["admin_a"], ("good.md", MANUAL), ("bad.exe", b"MZ"))
    assert resp.status_code == 415
    assert client.get("/documents", headers=h["admin_a"]).json() == []


def test_quota_exceeded_is_409(
    docs_client: tuple[TestClient, list], h: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = docs_client
    monkeypatch.setenv("MAX_DOCUMENTS_PER_TENANT", "2")
    ingestion_config.get_settings.cache_clear()
    files = [
        (f"doc{i}.txt", f"Document number {i} with enough text to be indexed.".encode()) for i in range(3)
    ]
    assert _upload(client, h["admin_a"], files[0], files[1]).status_code == 202
    resp = _upload(client, h["admin_a"], files[2])
    assert resp.status_code == 409 and "limit" in resp.json()["detail"]
    assert _upload(client, h["admin_a"], files[0]).status_code == 202  # re-upload is not a new document
    assert _upload(client, h["admin_b"], files[2]).status_code == 202  # the quota is per tenant


def test_other_tenant_gets_404(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    item = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    assert client.get(f"/documents/{item['document_id']}", headers=h["admin_b"]).status_code == 404
    assert client.delete(f"/documents/{item['document_id']}", headers=h["admin_b"]).status_code == 404
    assert client.get(f"/jobs/{item['job_id']}", headers=h["admin_b"]).status_code == 404
    assert client.get("/documents", headers=h["admin_b"]).json() == []
    # still intact for its owner
    assert client.get(f"/documents/{item['document_id']}", headers=h["admin_a"]).json()["status"] == "ready"
    assert len(_tenant_points(TENANT_A)) > 0


def test_same_file_in_two_tenants_is_two_documents(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    a = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    b = _upload(client, h["admin_b"], ("manual.md", MANUAL)).json()["jobs"][0]
    assert a["document_id"] != b["document_id"]
    assert {p.payload["doc_id"] for p in _tenant_points(TENANT_B)} == {b["document_id"]}


def test_delete_removes_row_jobs_and_points(
    docs_client: tuple[TestClient, list], h: dict, ingestion_env: str
) -> None:
    client, invalidated = docs_client
    item = _upload(client, h["admin_a"], ("manual.md", MANUAL)).json()["jobs"][0]
    keep = _upload(
        client, h["admin_a"], ("other.txt", b"Another document that must survive the delete.")
    ).json()
    invalidated.clear()

    resp = client.delete(f"/documents/{item['document_id']}", headers=h["admin_a"])
    assert resp.status_code == 204
    assert client.get(f"/documents/{item['document_id']}", headers=h["admin_a"]).status_code == 404
    assert client.get(f"/jobs/{item['job_id']}", headers=h["admin_a"]).status_code == 404
    assert {p.payload["doc_id"] for p in _tenant_points(TENANT_A)} == {keep["jobs"][0]["document_id"]}
    assert invalidated == [uuid.UUID(TENANT_A)]
    assert client.delete(f"/documents/{item['document_id']}", headers=h["admin_a"]).status_code == 404


def test_list_is_newest_first(docs_client: tuple[TestClient, list], h: dict, ingestion_env: str) -> None:
    client, _ = docs_client
    for name in ("first.txt", "second.txt"):
        _upload(client, h["admin_a"], (name, f"{name} has some text that is long enough.".encode()))
    engine = sa.create_engine(_sync_url(ingestion_env))  # make the order unambiguous
    with engine.begin() as conn:
        conn.execute(
            sa.update(Document)
            .where(Document.filename == "first.txt")
            .values(created_at=sa.text("'2020-01-01'"))
        )
    engine.dispose()
    names = [d["filename"] for d in client.get("/documents", headers=h["admin_a"]).json()]
    assert names == ["second.txt", "first.txt"]


def test_failed_parse_is_reported_on_the_job(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    item = _upload(client, h["admin_a"], ("scan.pdf", b"%PDF-1.4 not a real pdf")).json()["jobs"][0]
    job = client.get(f"/jobs/{item['job_id']}", headers=h["admin_a"]).json()
    assert job["status"] == "failed" and job["error"]
    assert client.get(f"/documents/{item['document_id']}", headers=h["admin_a"]).json()["status"] == "failed"


def test_invalid_ids_are_rejected(docs_client: tuple[TestClient, list], h: dict) -> None:
    client, _ = docs_client
    assert client.get("/documents/not-a-uuid", headers=h["admin_a"]).status_code == 422
    assert client.get(f"/jobs/{uuid.uuid4()}", headers=h["admin_a"]).status_code == 404


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("../../etc/passwd.txt", "passwd.txt"),
        ("C:\\Users\\me\\report.pdf", "report.pdf"),
        ("bad\x00name\x1f.md", "badname.md"),
        ("", "upload"),
        ("..", "upload"),
        ("  spaced.txt  ", "spaced.txt"),
    ],
)
def test_safe_filename(raw: str, safe: str) -> None:
    assert safe_filename(raw) == safe


def test_safe_filename_truncates_but_keeps_extension() -> None:
    name = safe_filename("x" * 400 + ".docx")
    assert len(name) == 255 and name.endswith(".docx")


def test_swagger_shows_file_pickers_for_upload(ingestion_env: str) -> None:
    """Swagger UI needs format=binary on the array items, or it renders text boxes instead of file pickers."""
    spec = create_app().openapi()
    ref = spec["paths"]["/documents"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"][
        "$ref"
    ]
    files = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]["properties"]["files"]
    assert files["type"] == "array"
    assert files["items"] == {"type": "string", "format": "binary"}
