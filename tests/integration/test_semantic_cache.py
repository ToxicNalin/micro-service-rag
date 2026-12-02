"""Step 4.3: semantic cache - hits, misses, the numbers guard, scopes, TTL, tenant isolation, invalidation."""

import math
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from common import embeddings, vectorstore
from retrieval_service import cache
from retrieval_service import config as retrieval_config
from retrieval_service.main import create_app
from tests.conftest import TEST_INTERNAL_TOKEN

TENANT_A, TENANT_B = str(uuid.uuid4()), str(uuid.uuid4())
SOURCES = [
    {
        "n": 1,
        "doc_id": "doc-1",
        "source": "manual.md",
        "page": None,
        "heading": "Warranty",
        "snippet": "two-year",
    }
]


@pytest.fixture
def mem(monkeypatch: pytest.MonkeyPatch, fake_embeddings: Any, fake_reranker: Any) -> Iterator[QdrantClient]:
    retrieval_config.get_settings.cache_clear()
    client = QdrantClient(":memory:")
    monkeypatch.setattr(vectorstore, "client", lambda: client)
    monkeypatch.setattr(cache, "_last_purge", 0.0)
    yield client
    client.close()
    retrieval_config.get_settings.cache_clear()


@pytest.fixture
def api(mem: QdrantClient, use_local_verifier: Any) -> Iterator[TestClient]:
    with TestClient(create_app()) as client:
        yield client


@pytest.fixture
def hdr(make_token: Any) -> dict[str, dict[str, str]]:
    def bearer(tid: str, role: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {make_token(tid, f'user-{role}-{tid[:4]}', role)}"}

    return {
        "a": bearer(TENANT_A, "member"),
        "a_admin": bearer(TENANT_A, "admin"),
        "b": bearer(TENANT_B, "member"),
        "b_admin": bearer(TENANT_B, "admin"),
    }


def _store(
    api: TestClient, h: dict[str, str], question: str, doc_ids: list[str] | None = None, answer: str = ""
) -> str:
    resp = api.post(
        "/cache/store",
        json={
            "question": question,
            "doc_ids": doc_ids,
            "answer": answer or f"Answer to: {question} [1]",
            "sources": SOURCES,
            "model": "test-model",
        },
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _lookup(api: TestClient, h: dict[str, str], question: str, doc_ids: list[str] | None = None) -> dict:
    resp = api.post("/cache/lookup", json={"question": question, "doc_ids": doc_ids}, headers=h)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _count(mem: QdrantClient, tenant: str) -> int:
    return mem.count("semantic_cache", count_filter=vectorstore.tenant_filter(tenant), exact=True).count


def _cosine(a: str, b: str) -> float:
    va = embeddings.embed_dense_query(cache.normalize_question(a))
    vb = embeddings.embed_dense_query(cache.normalize_question(b))
    return sum(x * y for x, y in zip(va, vb, strict=True)) / (math.hypot(*va) * math.hypot(*vb))


# ---------- hits and misses ----------


def test_store_then_lookup_same_question_hits(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    _store(api, hdr["a"], "How long is the X200 warranty?", answer="Two years [1].")
    body = _lookup(api, hdr["a"], "how long is the X200 warranty")
    assert body["hit"] is True
    assert body["answer"] == "Two years [1]." and body["sources"] == SOURCES
    assert body["similarity"] >= 0.95 and body["cached_question"] == "How long is the X200 warranty?"
    assert body["created_at"] is not None

    (point,) = mem.scroll("semantic_cache", limit=10, with_payload=True)[0]
    assert set(point.payload) == {  # type: ignore[arg-type]
        "tenant_id",
        "scope_key",
        "question",
        "normalized_question",
        "digit_tokens",
        "answer",
        "sources",
        "model",
        "created_at",
        "expires_at",
        "hit_count",
    }
    assert point.payload["tenant_id"] == TENANT_A and point.payload["digit_tokens"] == ["x200"]  # type: ignore[index]
    assert point.payload["expires_at"] - point.payload["created_at"] == 24 * 3600  # type: ignore[index]


def test_paraphrase_above_threshold_hits(api: TestClient, hdr: dict) -> None:
    _store(api, hdr["a"], "How long is the X200 warranty?")
    # exactly the same words in another order: the (bag-of-words) test embedding scores this 1.0
    asked = "The X200 warranty is how long?"
    assert _cosine("How long is the X200 warranty?", asked) >= 0.95
    body = _lookup(api, hdr["a"], asked)
    assert body["hit"] is True and body["cached_question"] == "How long is the X200 warranty?"


def test_threshold_controls_near_misses(api: TestClient, hdr: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    stored, asked = "How long is the X200 warranty?", "How long is the X200 warranty exactly?"
    _store(api, hdr["a"], stored)
    sim = _cosine(stored, asked)
    assert 0.80 < sim < 0.95, sim
    assert _lookup(api, hdr["a"], asked)["hit"] is False  # default threshold 0.95
    monkeypatch.setenv("SEMANTIC_CACHE_THRESHOLD", "0.8")
    retrieval_config.get_settings.cache_clear()
    assert _lookup(api, hdr["a"], asked)["hit"] is True


def test_unrelated_question_misses(api: TestClient, hdr: dict) -> None:
    _store(api, hdr["a"], "How long is the X200 warranty?")
    body = _lookup(api, hdr["a"], "Which Bluetooth codecs are supported?")
    assert body == {
        "hit": False,
        "answer": None,
        "sources": None,
        "similarity": None,
        "cached_question": None,
        "created_at": None,
    }


def test_numbers_guard_blocks_similar_question_about_another_model(
    api: TestClient, hdr: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = "How long does the battery of the X200 headphones last with noise cancelling switched on"
    asked = stored.replace("X200", "X300")
    monkeypatch.setenv("SEMANTIC_CACHE_THRESHOLD", "0.8")
    retrieval_config.get_settings.cache_clear()
    assert _cosine(stored, asked) >= 0.8, "the vectors alone would match - only the guard can stop it"
    _store(api, hdr["a"], stored)
    assert _lookup(api, hdr["a"], asked)["hit"] is False
    assert _lookup(api, hdr["a"], stored + "?")["hit"] is True


def test_different_document_scope_misses(api: TestClient, hdr: dict) -> None:
    _store(api, hdr["a"], "How long is the warranty?", doc_ids=["doc-1", "doc-2"])
    assert _lookup(api, hdr["a"], "How long is the warranty?")["hit"] is False  # scope "all"
    assert _lookup(api, hdr["a"], "How long is the warranty?", doc_ids=["doc-1"])["hit"] is False
    assert _lookup(api, hdr["a"], "How long is the warranty?", doc_ids=["doc-2", "doc-1"])["hit"] is True


def test_expired_entry_misses(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    point_id = _store(api, hdr["a"], "How long is the warranty?")
    mem.set_payload("semantic_cache", payload={"expires_at": 1.0}, points=[point_id], wait=True)
    assert _lookup(api, hdr["a"], "How long is the warranty?")["hit"] is False


def test_hit_count_increments(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    point_id = _store(api, hdr["a"], "How long is the warranty?")
    for _ in range(2):
        _lookup(api, hdr["a"], "How long is the warranty?")
    (rec,) = mem.retrieve("semantic_cache", ids=[point_id], with_payload=True)
    assert rec.payload["hit_count"] == 2  # type: ignore[index]


def test_storing_same_question_overwrites(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    first = _store(api, hdr["a"], "How long is the warranty?", answer="Old answer [1].")
    second = _store(api, hdr["a"], "how long is the WARRANTY", answer="New answer [1].")
    assert first == second and _count(mem, TENANT_A) == 1
    assert _lookup(api, hdr["a"], "How long is the warranty?")["answer"] == "New answer [1]."


# ---------- tenant isolation (I6) ----------


def test_tenant_b_cannot_hit_tenant_a_entry(api: TestClient, hdr: dict) -> None:
    _store(api, hdr["a"], "How long is the X200 warranty?", answer="Tenant A secret answer [1].")
    body = _lookup(api, hdr["b"], "How long is the X200 warranty?")
    assert body["hit"] is False and body["answer"] is None


def test_requests_cannot_carry_a_tenant(api: TestClient, hdr: dict) -> None:
    resp = api.post("/cache/lookup", json={"question": "q", "tenant_id": TENANT_B}, headers=hdr["a"])
    assert resp.status_code == 422
    resp = api.post(
        "/cache/store",
        json={"question": "q", "answer": "a", "sources": [], "model": "m", "tenant_id": TENANT_B},
        headers=hdr["a"],
    )
    assert resp.status_code == 422
    assert api.post("/cache/lookup", json={"question": "q"}).status_code == 401


# ---------- invalidation ----------


def test_internal_invalidate_deletes_only_that_tenant(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    for q in ("How long is the warranty?", "How long does the battery last?"):
        _store(api, hdr["a"], q)
    _store(api, hdr["b"], "How long is the warranty?")
    resp = api.post(
        "/internal/cache/invalidate",
        json={"tenant_id": TENANT_A},
        headers={"X-Internal-Token": TEST_INTERNAL_TOKEN},
    )
    assert resp.status_code == 200 and resp.json() == {"deleted": 2}
    assert _count(mem, TENANT_A) == 0 and _count(mem, TENANT_B) == 1
    assert _lookup(api, hdr["b"], "How long is the warranty?")["hit"] is True


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Token": "wrong"}], ids=["missing", "wrong"])
def test_internal_route_needs_internal_token(api: TestClient, hdr: dict, headers: dict[str, str]) -> None:
    _store(api, hdr["a"], "How long is the warranty?")
    resp = api.post("/internal/cache/invalidate", json={"tenant_id": TENANT_A}, headers=headers)
    assert resp.status_code == 403
    # a user's JWT is not an internal token either
    resp = api.post("/internal/cache/invalidate", json={"tenant_id": TENANT_A}, headers=hdr["a_admin"])
    assert resp.status_code == 403
    assert _lookup(api, hdr["a"], "How long is the warranty?")["hit"] is True


def test_admin_clear_cache_is_tenant_scoped(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    _store(api, hdr["a"], "How long is the warranty?")
    _store(api, hdr["b"], "How long is the warranty?")
    assert api.delete("/cache", headers=hdr["a"]).status_code == 403  # members can't clear
    resp = api.delete("/cache", headers=hdr["a_admin"])
    assert resp.status_code == 200 and resp.json() == {"deleted": 1}
    assert _count(mem, TENANT_A) == 0 and _count(mem, TENANT_B) == 1
    assert api.delete("/cache", headers=hdr["a_admin"]).json() == {"deleted": 0}


async def test_ingestion_cache_client_invalidates_via_retrieval(
    api: TestClient, hdr: dict, mem: QdrantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ingestion client -> the real retrieval route (in-process): uploads/deletes clear the cache."""
    from ingestion_service import cache_client
    from ingestion_service import config as ingestion_config

    _store(api, hdr["a"], "How long is the warranty?")
    _store(api, hdr["b"], "How long is the warranty?")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///unused.db")
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval.test")
    ingestion_config.get_settings.cache_clear()
    monkeypatch.setattr(cache_client, "_transport", httpx.ASGITransport(app=api.app))

    await cache_client.invalidate_tenant_cache(uuid.UUID(TENANT_A))
    assert _count(mem, TENANT_A) == 0 and _count(mem, TENANT_B) == 1
    ingestion_config.get_settings.cache_clear()


# ---------- housekeeping ----------


def test_purge_expired_runs_across_tenants(api: TestClient, hdr: dict, mem: QdrantClient) -> None:
    old_a = _store(api, hdr["a"], "Old question A?")
    old_b = _store(api, hdr["b"], "Old question B?")
    _store(api, hdr["a"], "Fresh question?")
    mem.set_payload("semantic_cache", payload={"expires_at": 1.0}, points=[old_a, old_b], wait=True)
    cache.purge_expired()
    remaining = {p.payload["question"] for p in mem.scroll("semantic_cache", limit=10, with_payload=True)[0]}  # type: ignore[index]
    assert remaining == {"Fresh question?"}


def test_purge_runs_at_most_every_ten_minutes(
    api: TestClient, hdr: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(cache, "purge_expired", lambda: calls.append(1))
    for i in range(3):
        _store(api, hdr["a"], f"Question number {i}?")
    assert len(calls) == 1
    monkeypatch.setattr(cache, "_last_purge", 0.0)  # ten minutes later
    _store(api, hdr["a"], "Another question?")
    assert len(calls) == 2
