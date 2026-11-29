"""Tell the retrieval service to drop a tenant's cached answers after its documents change (I6)."""

import logging
import uuid

import httpx

from common.security import internal_headers
from ingestion_service.config import get_settings

log = logging.getLogger(__name__)

TIMEOUT_S = 5.0
_transport: httpx.AsyncBaseTransport | None = None  # tests inject an httpx.MockTransport here


async def invalidate_tenant_cache(tenant_id: uuid.UUID) -> None:
    """POST /internal/cache/invalidate on retrieval; log a warning on failure and never raise."""
    url = f"{get_settings().retrieval_url.rstrip('/')}/internal/cache/invalidate"
    extra = {"tenant_id": str(tenant_id)}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=_transport) as client:
            resp = await client.post(url, json={"tenant_id": str(tenant_id)}, headers=internal_headers())
    except Exception as exc:  # the cache TTL is the backstop, so a failure must never break ingestion
        log.warning("cache invalidation failed", extra={**extra, "error": type(exc).__name__})
        return
    if resp.status_code >= 400:
        log.warning("cache invalidation rejected", extra={**extra, "status": resp.status_code})
        return
    deleted = None
    try:
        deleted = resp.json().get("deleted")
    except ValueError:
        pass
    log.info("tenant cache invalidated", extra={**extra, "deleted": deleted})
