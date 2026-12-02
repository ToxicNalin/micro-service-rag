"""Retrieval service API. Step 4.1: startup, collections and health; Step 4.2 adds hybrid search."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient, models

from common import vectorstore
from retrieval_service import config as retrieval_config
from retrieval_service.main import create_app
from retrieval_service.schemas import CacheStoreRequest, InvalidateRequest, SearchRequest


@pytest.fixture
def retrieval_env(monkeypatch: pytest.MonkeyPatch, fake_embeddings: Any) -> Iterator[QdrantClient]:
    """Fake models and an EMPTY in-memory Qdrant: startup must create both collections."""
    retrieval_config.get_settings.cache_clear()
    mem = QdrantClient(":memory:")
    monkeypatch.setattr(vectorstore, "client", lambda: mem)
    yield mem
    mem.close()
    retrieval_config.get_settings.cache_clear()


@pytest.fixture
def retrieval_client(retrieval_env: QdrantClient) -> Iterator[TestClient]:
    with TestClient(create_app()) as client:
        yield client


# ---------- startup and health ----------


def test_startup_creates_both_collections(retrieval_client: TestClient, retrieval_env: QdrantClient) -> None:
    chunks = retrieval_env.get_collection("documents").config.params
    cache = retrieval_env.get_collection("semantic_cache").config.params
    assert chunks.vectors["dense"].size == 64  # type: ignore[index]  (fake model dim)
    assert chunks.sparse_vectors["sparse"].modifier == models.Modifier.IDF  # type: ignore[index]
    assert cache.vectors["q"].size == 64  # type: ignore[index]
    assert cache.vectors["q"].distance == models.Distance.COSINE  # type: ignore[index]


def test_startup_keeps_existing_collections(retrieval_env: QdrantClient) -> None:
    """Ingestion usually creates `documents` first; retrieval must not touch its data."""
    vectorstore.ensure_chunks_collection(64)
    retrieval_env.upsert(
        "documents",
        points=[
            models.PointStruct(
                id=vectorstore.chunk_point_id("d", 0),
                vector={
                    "dense": [1.0] + [0.0] * 63,
                    "sparse": models.SparseVector(indices=[1], values=[1.0]),
                },
                payload={"tenant_id": "t", "doc_id": "d", "chunk_index": 0},
            )
        ],
    )
    with TestClient(create_app()):
        pass
    assert retrieval_env.count("documents").count == 1


def test_health_ok(retrieval_client: TestClient) -> None:
    resp = retrieval_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "qdrant": "ok"}
    assert len(resp.headers["X-Request-ID"]) == 32


def test_health_reports_qdrant_down(retrieval_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    class Down:
        def get_collections(self) -> None:
            raise ConnectionError("qdrant is down")

    monkeypatch.setattr(vectorstore, "client", lambda: Down())
    resp = retrieval_client.get("/health")
    assert resp.status_code == 503 and resp.json() == {"status": "ok", "qdrant": "down"}


def test_unhandled_error_is_generic(retrieval_env: QdrantClient) -> None:
    app: FastAPI = create_app()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail that must not leak")

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/boom", headers={"X-Request-ID": "req-ret-1"})
    assert resp.status_code == 500
    assert resp.json() == {"detail": "internal error", "request_id": "req-ret-1"}


# ---------- request models (I1: no tenant in requests) ----------


def test_search_request_rejects_tenant_and_validates_ranges() -> None:
    with pytest.raises(ValueError):
        SearchRequest(query="q", tenant_id="other")  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        SearchRequest(query="")
    with pytest.raises(ValueError):
        SearchRequest(query="q", top_k=21)
    with pytest.raises(ValueError):
        SearchRequest(query="q", sub_queries=["a"] * 6)
    with pytest.raises(ValueError):
        SearchRequest(query="q", candidates=4)
    with pytest.raises(ValueError):
        SearchRequest(query="q", min_relevance=1.5)
    req = SearchRequest(query="battery life")
    assert (req.top_k, req.candidates, req.rerank, req.expand_neighbors, req.sub_queries) == (
        6,
        None,
        True,
        True,
        [],
    )


def test_cache_store_rejects_tenant() -> None:
    with pytest.raises(ValueError):
        CacheStoreRequest(question="q", answer="a", sources=[], model="m", tenant_id="x")  # type: ignore[call-arg]


def test_invalidate_request_requires_tenant() -> None:
    with pytest.raises(ValueError):
        InvalidateRequest(tenant_id="")
    assert InvalidateRequest(tenant_id="abc").tenant_id == "abc"
