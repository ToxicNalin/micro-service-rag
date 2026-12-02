"""Admin-only maintenance: clear the tenant's semantic cache."""

from fastapi import APIRouter, Depends, Request, Response

from common.security import Principal, require_admin
from gateway_service.clients import ServiceClients, relay
from gateway_service.ratelimit import client_ip

router = APIRouter(prefix="/api", tags=["admin"])


@router.delete("/cache")
async def clear_cache(request: Request, principal: Principal = Depends(require_admin)) -> Response:
    """Delete every cached answer of the admin's tenant: `{deleted: n}`."""
    clients: ServiceClients = request.app.state.clients
    return relay(
        await clients.request(
            "retrieval", "DELETE", "/cache", principal=principal, client_ip=client_ip(request)
        )
    )
