"""Hybrid search in one tenant: dense + BM25 (per-tenant IDF) -> RRF -> cross-encoder rerank -> neighbours.

Every Qdrant call here is built with common.vectorstore.tenant_filter() (invariant I2), and the sparse
prefetch uses tenant_search_params() so BM25 statistics come from the tenant's own documents only (I3).
"""

import logging
import time
from functools import lru_cache
from typing import Any

from fastembed.rerank.cross_encoder import TextCrossEncoder
from qdrant_client import models

from common import embeddings, vectorstore
from retrieval_service.config import get_settings
from retrieval_service.fusion import dedupe_queries, reciprocal_rank_fusion, sigmoid
from retrieval_service.schemas import SearchRequest, SearchResponse, SearchResult

log = logging.getLogger(__name__)

MIN_OVERLAP_TO_MERGE = 20  # shorter suffix/prefix matches between neighbours are treated as chance


@lru_cache
def reranker() -> TextCrossEncoder:
    """The cached cross-encoder reranker (loaded once per process; downloads on first use)."""
    s = get_settings()
    return TextCrossEncoder(model_name=s.rerank_model, cache_dir=s.model_cache)


def hybrid_search(
    tenant_id: str, query: str, limit: int, doc_ids: list[str] | None
) -> list[models.ScoredPoint]:
    """One Qdrant query: dense and sparse prefetches (both tenant-filtered) fused with RRF."""
    dense, sparse = embeddings.embed_query(query)
    flt = vectorstore.tenant_filter(tenant_id, doc_ids=doc_ids)
    return (
        vectorstore.client()
        .query_points(
            collection_name=get_settings().chunks_collection,
            prefetch=[
                models.Prefetch(query=dense, using="dense", filter=flt, limit=limit),
                models.Prefetch(
                    query=sparse,
                    using="sparse",
                    filter=flt,
                    params=vectorstore.tenant_search_params(tenant_id),
                    limit=limit,
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            query_filter=flt,  # defence in depth: the fused stage is tenant-filtered too
            limit=limit,
            with_payload=True,
        )
        .points
    )


def rerank_points(
    query: str, fused: list[tuple[models.ScoredPoint, float]]
) -> list[tuple[models.ScoredPoint, float, float]]:
    """Score each candidate's embed_text against the original question; return (point, fused, relevance)."""
    if not fused:
        return []
    texts = [(p.payload or {}).get("embed_text") or (p.payload or {}).get("text") or "" for p, _ in fused]
    logits = list(reranker().rerank(query, texts))
    scored = [
        (p, fused_score, sigmoid(float(logit))) for (p, fused_score), logit in zip(fused, logits, strict=True)
    ]
    scored.sort(key=lambda r: r[2], reverse=True)
    return scored


def _join_neighbours(texts: list[str]) -> str:
    """Join consecutive chunks, dropping the overlap the chunker repeats at the start of each chunk."""
    if not texts:
        return ""
    out = texts[0]
    for nxt in texts[1:]:
        overlap = 0
        for k in range(min(len(out), len(nxt)), MIN_OVERLAP_TO_MERGE - 1, -1):
            if out.endswith(nxt[:k]):
                overlap = k
                break
        out = out + nxt[overlap:] if overlap else f"{out}\n{nxt}"
    return out


def expand_context(tenant_id: str, payload: dict[str, Any]) -> str:
    """The chunk plus its neighbours (chunk_index - 1 .. + 1) from the same document, in order."""
    index = int(payload.get("chunk_index", 0))
    flt = vectorstore.tenant_filter(
        tenant_id,
        doc_ids=[str(payload["doc_id"])],
        must=[models.FieldCondition(key="chunk_index", range=models.Range(gte=index - 1, lte=index + 1))],
    )
    records, _ = vectorstore.client().scroll(
        collection_name=get_settings().chunks_collection,
        scroll_filter=flt,
        limit=3,
        with_payload=["chunk_index", "text"],
        with_vectors=False,
    )
    ordered = sorted(records, key=lambda r: (r.payload or {}).get("chunk_index", 0))
    texts = [(r.payload or {}).get("text", "") for r in ordered]
    return _join_neighbours([t for t in texts if t]) or str(payload.get("text", ""))


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


def run_search(req: SearchRequest, tenant_id: str) -> SearchResponse:
    """The full pipeline: multi-query hybrid search, RRF across queries, rerank, filter, expand."""
    started = time.perf_counter()
    queries = dedupe_queries([req.query, *req.sub_queries])
    timings: dict[str, float] = {}
    settings = get_settings()
    if req.doc_ids == [] or not vectorstore.client().collection_exists(settings.chunks_collection):
        return SearchResponse(results=[], queries=queries, timings={"total_ms": _ms(started)})

    limit = req.candidates or settings.retrieval_candidates
    t = time.perf_counter()
    lists = [hybrid_search(tenant_id, q, limit, req.doc_ids) for q in queries]
    timings["search_ms"] = _ms(t)
    fused = reciprocal_rank_fusion(lists, key=lambda p: p.id)[:limit]

    t = time.perf_counter()
    ranked: list[tuple[models.ScoredPoint, float, float | None]]
    ranked = list(rerank_points(req.query, fused)) if req.rerank else [(p, s, None) for p, s in fused]
    timings["rerank_ms"] = _ms(t)
    if req.min_relevance is not None:
        ranked = [r for r in ranked if r[2] is None or r[2] >= req.min_relevance]
    top = ranked[: req.top_k]

    t = time.perf_counter()
    results = []
    for point, fused_score, relevance in top:
        payload = point.payload or {}
        text = str(payload.get("text", ""))
        results.append(
            SearchResult(
                id=str(point.id),
                doc_id=str(payload.get("doc_id", "")),
                source=str(payload.get("source", "")),
                page=payload.get("page"),
                heading=payload.get("heading"),
                chunk_index=int(payload.get("chunk_index", 0)),
                text=text,
                context=expand_context(tenant_id, payload) if req.expand_neighbors else text,
                fused_score=round(fused_score, 6),
                relevance=None if relevance is None else round(relevance, 4),
            )
        )
    timings["expand_ms"] = _ms(t)
    timings["total_ms"] = _ms(started)
    log.info(
        "search",
        extra={
            "tenant_id": tenant_id,
            "queries": len(queries),
            "candidates": len(fused),
            "results": len(results),
        },
    )
    return SearchResponse(results=results, queries=queries, timings=timings)
