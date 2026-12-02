"""Semantic-cache routes. The tenant comes from the token (I1), except on the internal invalidate route,
which a trusted service calls with X-Internal-Token (the one documented exception)."""

from fastapi import APIRouter, Depends, HTTPException, status

from common.security import Principal, get_principal, require_admin, require_internal_token
from retrieval_service import cache
from retrieval_service.config import get_settings
from retrieval_service.schemas import (
    CacheLookupRequest,
    CacheLookupResponse,
    CacheStoreRequest,
    CacheStoreResponse,
    InvalidateRequest,
    InvalidateResponse,
)

router = APIRouter(tags=["cache"])


@router.post("/cache/lookup")
def cache_lookup(
    req: CacheLookupRequest, principal: Principal = Depends(get_principal)
) -> CacheLookupResponse:
    """Look up a cached answer within the caller's tenant and document scope."""
    return cache.lookup(
        principal.tenant_id, req.question, req.doc_ids, get_settings().semantic_cache_threshold
    )


@router.post("/cache/store")
def cache_store(req: CacheStoreRequest, principal: Principal = Depends(get_principal)) -> CacheStoreResponse:
    """Store an answer in the caller's tenant cache."""
    try:
        point_id = cache.store(
            principal.tenant_id, req.question, req.doc_ids, req.answer, req.sources, req.model
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    return CacheStoreResponse(id=point_id)


@router.delete("/cache")
def cache_clear(principal: Principal = Depends(require_admin)) -> InvalidateResponse:
    """Clear the caller's tenant cache (admins only)."""
    return InvalidateResponse(deleted=cache.invalidate_tenant(principal.tenant_id))


@router.post("/internal/cache/invalidate", dependencies=[Depends(require_internal_token)])
def internal_invalidate(body: InvalidateRequest) -> InvalidateResponse:
    """Service-to-service: drop one tenant's cache after its documents changed."""
    return InvalidateResponse(deleted=cache.invalidate_tenant(body.tenant_id))
