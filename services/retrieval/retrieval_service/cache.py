"""Semantic answer cache in Qdrant, scoped by tenant and document filter (invariant I6).

A lookup hits only if the cached question is close enough (cosine >= threshold), in the same tenant and
document scope, not expired, and mentions exactly the same numbers/model names (the numbers guard).
"""

import hashlib
import logging
import re
import threading
import time
import unicodedata
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from qdrant_client import models

from common import embeddings, vectorstore
from retrieval_service.config import get_settings
from retrieval_service.schemas import CacheLookupResponse

log = logging.getLogger(__name__)

PURGE_INTERVAL_S = 600.0
_DIGIT_TOKEN = re.compile(r"[\w.]*\d[\w.]*")
_purge_lock = threading.Lock()
_last_purge = 0.0


def normalize_question(q: str) -> str:
    """NFKC, lower-case, collapse whitespace, strip, then drop trailing '?', '!' and '.'."""
    text = " ".join(unicodedata.normalize("NFKC", q).lower().split())
    return text.rstrip("?!. ").strip()


def digit_tokens(q: str) -> list[str]:
    """Sorted unique tokens that contain a digit ("x200", "2023", "v1.2"): the numbers guard."""
    tokens = {m.group(0).strip(".") for m in _DIGIT_TOKEN.finditer(normalize_question(q))}
    return sorted(t for t in tokens if any(ch.isdigit() for ch in t))


def scope_key(doc_ids: list[str] | None) -> str:
    """'all' without a document filter, else the first 16 hex chars of sha1 of the sorted unique IDs."""
    if doc_ids is None:
        return "all"
    joined = ",".join(sorted(set(doc_ids)))
    return hashlib.sha1(joined.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def cache_point_id(tenant_id: str, scope: str, normalized: str) -> str:
    """Deterministic point ID, so storing the same question again overwrites the entry."""
    return str(uuid5(NAMESPACE_URL, f"{tenant_id}:{scope}:{normalized}"))


def _collection() -> str:
    return get_settings().cache_collection


def lookup(tenant_id: str, question: str, doc_ids: list[str] | None, threshold: float) -> CacheLookupResponse:
    """Return the best cached answer for a near-identical question in this tenant and scope, or a miss."""
    norm = normalize_question(question)
    if not norm:
        return CacheLookupResponse(hit=False)
    wanted_digits = digit_tokens(norm)
    vector = embeddings.embed_dense_query(norm)
    flt = vectorstore.tenant_filter(
        tenant_id,
        must=[
            models.FieldCondition(key="scope_key", match=models.MatchValue(value=scope_key(doc_ids))),
            models.FieldCondition(key="expires_at", range=models.Range(gt=time.time())),
        ],
    )
    hits = (
        vectorstore.client()
        .query_points(
            collection_name=_collection(),
            query=vector,
            using="q",
            query_filter=flt,
            limit=3,
            score_threshold=threshold,
            with_payload=True,
        )
        .points
    )
    for hit in hits:  # best first
        payload: dict[str, Any] = hit.payload or {}
        if list(payload.get("digit_tokens") or []) != wanted_digits:
            continue  # e.g. "X200 battery" must not reuse the answer for "X300 battery"
        _bump_hit_count(tenant_id, str(hit.id), int(payload.get("hit_count") or 0))
        log.info("cache hit", extra={"tenant_id": tenant_id, "similarity": round(hit.score, 4)})
        return CacheLookupResponse(
            hit=True,
            answer=payload.get("answer"),
            sources=payload.get("sources") or [],
            similarity=round(float(hit.score), 4),
            cached_question=payload.get("question"),
            created_at=payload.get("created_at"),
        )
    return CacheLookupResponse(hit=False)


def _bump_hit_count(tenant_id: str, point_id: str, current: int) -> None:
    """Best effort: increment hit_count (selected through the tenant filter, never by bare ID)."""
    try:
        vectorstore.client().set_payload(
            collection_name=_collection(),
            payload={"hit_count": current + 1},
            points=models.FilterSelector(
                filter=vectorstore.tenant_filter(tenant_id, must=[models.HasIdCondition(has_id=[point_id])])
            ),
            wait=False,
        )
    except Exception:
        log.warning("could not update cache hit_count", exc_info=True)


def store(
    tenant_id: str,
    question: str,
    doc_ids: list[str] | None,
    answer: str,
    sources: list[dict[str, Any]],
    model: str,
) -> str:
    """Upsert one cache entry (overwriting the same question) and return its point ID."""
    settings = get_settings()
    norm = normalize_question(question)
    if not norm:
        raise ValueError("question is empty after normalization")
    scope = scope_key(doc_ids)
    now = time.time()
    point_id = cache_point_id(tenant_id, scope, norm)
    vectorstore.client().upsert(
        collection_name=settings.cache_collection,
        points=[
            models.PointStruct(
                id=point_id,
                vector={"q": embeddings.embed_dense_query(norm)},
                payload={
                    "tenant_id": tenant_id,
                    "scope_key": scope,
                    "question": question,
                    "normalized_question": norm,
                    "digit_tokens": digit_tokens(norm),
                    "answer": answer,
                    "sources": sources,
                    "model": model,
                    "created_at": now,
                    "expires_at": now + settings.semantic_cache_ttl_hours * 3600,
                    "hit_count": 0,
                },
            )
        ],
        wait=True,
    )
    log.info("cache store", extra={"tenant_id": tenant_id, "scope_key": scope})
    _maybe_purge(now)
    return point_id


def _maybe_purge(now: float) -> None:
    """Run purge_expired() at most once every PURGE_INTERVAL_S per process."""
    global _last_purge
    with _purge_lock:
        if now - _last_purge < PURGE_INTERVAL_S:
            return
        _last_purge = now
    try:
        purge_expired()
    except Exception:
        log.warning("cache purge failed", exc_info=True)


def invalidate_tenant(tenant_id: str) -> int:
    """Delete every cache entry of one tenant; return how many there were."""
    flt = vectorstore.tenant_filter(tenant_id)
    client = vectorstore.client()
    count = int(client.count(collection_name=_collection(), count_filter=flt, exact=True).count)
    if count:
        client.delete(
            collection_name=_collection(), points_selector=models.FilterSelector(filter=flt), wait=True
        )
    log.info("tenant cache invalidated", extra={"tenant_id": tenant_id, "deleted": count})
    return count


def purge_expired() -> None:
    """Housekeeping across all tenants: delete entries whose expires_at has passed."""
    vectorstore.client().delete(
        collection_name=_collection(),
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[models.FieldCondition(key="expires_at", range=models.Range(lt=time.time()))]
            )
        ),
        wait=True,
    )
