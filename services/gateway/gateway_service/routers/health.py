"""GET /health: the gateway plus every service it depends on."""

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway_service.clients import SERVICES, ServiceClients

log = logging.getLogger(__name__)
router = APIRouter(tags=["health"])

CHECK_TIMEOUT_S = 5.0


async def _service_ok(clients: ServiceClients, service: str) -> bool:
    try:
        resp = await clients.request(service, "GET", "/health", timeout=CHECK_TIMEOUT_S)
        return resp.status_code == 200
    except Exception:
        return False


async def _redis_ok(request: Request) -> bool:
    try:
        return bool(await asyncio.wait_for(request.app.state.redis.ping(), CHECK_TIMEOUT_S))
    except Exception:
        return False


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    """Check auth, ingestion, retrieval and Redis in parallel; HTTP 503 if anything is down."""
    clients: ServiceClients = request.app.state.clients
    results = await asyncio.gather(*(_service_ok(clients, s) for s in SERVICES), _redis_ok(request))
    body = {"gateway": "ok"}
    body.update(
        {name: "ok" if ok else "down" for name, ok in zip((*SERVICES, "redis"), results, strict=True)}
    )
    all_ok = all(results)
    if not all_ok:
        log.warning("health check degraded", extra={"checks": body})
    return JSONResponse(body, status_code=200 if all_ok else 503)
