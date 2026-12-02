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
def retrieval_env(
    monkeypatch: pytest.MonkeyPatch, fake_embeddings: Any, fake_reranker: Any
) -> Iterator[QdrantClient]:
    """Fake models + reranker and an EMPTY in-memory Qdrant: startup must create both collections."""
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


# ---------- Step 4.2: hybrid search ----------

TENANT_A, TENANT_B, TENANT_EMPTY = "tenant-aaaa", "tenant-bbbb", "tenant-empty"
MANUAL = """# X200 Manual

## Overview
The X200 are over-ear wireless headphones with active noise cancellation.
They weigh 254 grams and fold flat into the included travel case.

## Battery
The battery lasts about 30 hours with ANC on and 40 hours with ANC off.
A full charge over USB-C takes 90 minutes.
A 10-minute quick charge gives 5 hours of playback.

## Warranty
The X200 comes with a two-year limited warranty covering manufacturing defects.
Water damage and lost ear cushions are not covered by the warranty.
To make a warranty claim, email support with your order number.

## Troubleshooting
If the headphones will not pair, hold the power button for 10 seconds to reset them.
"""
PRICING = """# Price list
The X200 costs 199 euros. Spare ear cushions cost 15 euros per pair.
Shipping is free for orders above 50 euros.
"""


def _index(tenant: str, doc_id: str, filename: str, text: str, chunk_size: int = 160) -> int:
    """Index a document exactly as the ingestion service would (chunker -> embeddings -> indexer)."""
    from common import embeddings
    from ingestion_service.chunker import build_chunks
    from ingestion_service.indexer import index_chunks
    from ingestion_service.parsers import parse

    chunks = build_chunks(parse(filename, text.encode()), filename, chunk_size, 30)
    dense, sparse = embeddings.embed_passages([c.embed_text for c in chunks])
    return index_chunks(tenant, doc_id, filename, chunks, dense, sparse)


@pytest.fixture
def search_client(retrieval_client: TestClient, use_local_verifier: Any) -> TestClient:
    """Retrieval app with tenant A (manual + pricing), tenant B (its own copy of the manual), C (nothing)."""
    _index(TENANT_A, "doc-a-manual", "manual.md", MANUAL)
    _index(TENANT_A, "doc-a-pricing", "pricing.md", PRICING)
    _index(TENANT_B, "doc-b-manual", "manual.md", MANUAL)
    return retrieval_client


def _search(client: TestClient, token: str, **body: Any) -> Any:
    resp = client.post("/search", json=body, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
def tokens(make_token: Any) -> dict[str, str]:
    return {t: make_token(t, f"user-{t}", "member") for t in (TENANT_A, TENANT_B, TENANT_EMPTY)}


def test_answer_chunk_ranks_first(search_client: TestClient, tokens: dict[str, str]) -> None:
    body = _search(search_client, tokens[TENANT_A], query="How long is the warranty on the X200?")
    top = body["results"][0]
    assert "Warranty" in (top["heading"] or "") and "two-year" in top["context"]
    assert top["source"] == "manual.md" and top["doc_id"] == "doc-a-manual"
    assert 0.0 <= top["relevance"] <= 1.0
    assert [r["relevance"] for r in body["results"]] == sorted(
        (r["relevance"] for r in body["results"]), reverse=True
    )
    assert set(body["timings"]) >= {"search_ms", "rerank_ms", "expand_ms", "total_ms"}


def test_reranker_scores_against_original_question(
    search_client: TestClient, tokens: dict[str, str], fake_reranker: Any
) -> None:
    _search(search_client, tokens[TENANT_A], query="battery hours", sub_queries=["quick charge"])
    (query, docs), *_ = fake_reranker.calls
    assert query == "battery hours"  # sub-queries widen recall, but ranking uses the user's question
    assert all(d.startswith("[") for d in docs)  # embed_text (with its [file › heading] header) is scored


def test_doc_ids_restrict_results(search_client: TestClient, tokens: dict[str, str]) -> None:
    body = _search(search_client, tokens[TENANT_A], query="warranty claim", doc_ids=["doc-a-pricing"])
    assert body["results"] and {r["doc_id"] for r in body["results"]} == {"doc-a-pricing"}
    assert (
        _search(search_client, tokens[TENANT_A], query="warranty", doc_ids=["no-such-doc"])["results"] == []
    )
    assert _search(search_client, tokens[TENANT_A], query="warranty", doc_ids=[])["results"] == []


def test_expand_neighbors_returns_longer_context(search_client: TestClient, tokens: dict[str, str]) -> None:
    on = _search(search_client, tokens[TENANT_A], query="quick charge playback", top_k=3)["results"]
    off = _search(
        search_client, tokens[TENANT_A], query="quick charge playback", top_k=3, expand_neighbors=False
    )
    assert all(r["context"] == r["text"] for r in off["results"])
    expanded = [r for r in on if len(r["context"]) > len(r["text"])]
    assert expanded, "neighbour expansion should add surrounding chunks"
    r = expanded[0]
    assert r["text"] in r["context"]
    # the chunker's overlap must not be repeated where neighbours are stitched together
    for sentence in ("A full charge over USB-C takes 90 minutes.", "The X200 comes with a two-year"):
        assert r["context"].count(sentence) <= 1


def test_tenant_without_documents_gets_nothing(search_client: TestClient, tokens: dict[str, str]) -> None:
    body = _search(search_client, tokens[TENANT_EMPTY], query="How long is the warranty on the X200?")
    assert body["results"] == []


def test_tenant_b_never_sees_tenant_a_chunks(search_client: TestClient, tokens: dict[str, str]) -> None:
    """Both tenants hold the exact same manual; the exact same query must stay inside each tenant."""
    query = "The X200 comes with a two-year limited warranty covering manufacturing defects."
    a = _search(search_client, tokens[TENANT_A], query=query, top_k=20)["results"]
    b = _search(search_client, tokens[TENANT_B], query=query, top_k=20)["results"]
    assert a and b
    assert {r["doc_id"] for r in a} <= {"doc-a-manual", "doc-a-pricing"}
    assert {r["doc_id"] for r in b} == {"doc-b-manual"}
    assert not {r["id"] for r in a} & {r["id"] for r in b}
    # even naming A's document explicitly does not let B reach it
    assert _search(search_client, tokens[TENANT_B], query=query, doc_ids=["doc-a-manual"])["results"] == []


def test_rerank_off(search_client: TestClient, tokens: dict[str, str], fake_reranker: Any) -> None:
    body = _search(search_client, tokens[TENANT_A], query="warranty", rerank=False)
    assert body["results"] and all(r["relevance"] is None for r in body["results"])
    assert [r["fused_score"] for r in body["results"]] == sorted(
        (r["fused_score"] for r in body["results"]), reverse=True
    )
    assert fake_reranker.calls == []


def test_min_relevance_and_top_k(search_client: TestClient, tokens: dict[str, str]) -> None:
    all_hits = _search(search_client, tokens[TENANT_A], query="warranty claim order number", top_k=20)[
        "results"
    ]
    strict = _search(search_client, tokens[TENANT_A], query="warranty claim order number", min_relevance=0.7)
    assert all(r["relevance"] >= 0.7 for r in strict["results"])
    assert len(strict["results"]) < len(all_hits)
    assert len(_search(search_client, tokens[TENANT_A], query="warranty", top_k=2)["results"]) == 2


def test_sub_queries_are_deduplicated_and_widen_recall(
    search_client: TestClient, tokens: dict[str, str]
) -> None:
    body = _search(
        search_client,
        tokens[TENANT_A],
        query="warranty",
        sub_queries=["Warranty ", "price of spare ear cushions"],
        top_k=20,
    )
    assert body["queries"] == ["warranty", "price of spare ear cushions"]
    assert {"doc-a-manual", "doc-a-pricing"} <= {r["doc_id"] for r in body["results"]}


def test_missing_collection_gives_empty_results(
    search_client: TestClient, tokens: dict[str, str], retrieval_env: QdrantClient
) -> None:
    retrieval_env.delete_collection("documents")
    assert _search(search_client, tokens[TENANT_A], query="warranty")["results"] == []


def test_search_requires_token_and_rejects_tenant_in_body(
    search_client: TestClient, tokens: dict[str, str]
) -> None:
    assert search_client.post("/search", json={"query": "warranty"}).status_code == 401
    resp = search_client.post(
        "/search",
        json={"query": "warranty", "tenant_id": TENANT_B},
        headers={"Authorization": f"Bearer {tokens[TENANT_A]}"},
    )
    assert resp.status_code == 422


def test_join_neighbours_removes_overlap() -> None:
    from retrieval_service.search import _join_neighbours

    first = "Alpha beta gamma delta epsilon zeta eta theta iota kappa."
    second = "eta theta iota kappa. Lambda mu nu xi omicron."  # starts with the end of `first`
    assert (
        _join_neighbours([first, second])
        == "Alpha beta gamma delta epsilon zeta eta theta iota kappa. Lambda mu nu xi omicron."
    )
    assert _join_neighbours(["One part.", "Two part."]) == "One part.\nTwo part."
    assert _join_neighbours([]) == ""
