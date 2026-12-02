"""User management for admins, forwarded to auth. The gateway checks the role; auth checks the token again."""

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from common.security import Principal, require_admin
from gateway_service.clients import ServiceClients, relay
from gateway_service.ratelimit import client_ip

router = APIRouter(prefix="/api/users", tags=["users"])

Role = Literal["member", "admin"]


class _Body(BaseModel):
    """Request bodies forbid extra fields, so a stray tenant_id is a 422 (I1). Auth checks the values."""

    model_config = ConfigDict(extra="forbid")


class CreateUserBody(_Body):
    """A new user in the admin's own tenant."""

    email: str = Field(examples=["bob@acme.example"])
    full_name: str = Field(examples=["Bob Member"])
    password: str
    role: Role = "member"


class UpdateUserBody(_Body):
    """Partial update; omitted fields are left unchanged."""

    full_name: str | None = None
    role: Role | None = None
    is_active: bool | None = None


async def _auth(request: Request, principal: Principal, method: str, path: str, **kwargs: Any) -> Response:
    """Forward to auth with the admin's token and relay the answer (status code included)."""
    clients: ServiceClients = request.app.state.clients
    upstream = await clients.request(
        "auth", method, path, principal=principal, client_ip=client_ip(request), **kwargs
    )
    return relay(upstream)


@router.get("")
async def list_users(request: Request, principal: Principal = Depends(require_admin)) -> Response:
    """List the users of the admin's tenant."""
    return await _auth(request, principal, "GET", "/users")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user(
    body: CreateUserBody, request: Request, principal: Principal = Depends(require_admin)
) -> Response:
    """Create a user in the admin's tenant."""
    return await _auth(request, principal, "POST", "/users", json=body.model_dump())


@router.patch("/{user_id}")
async def update_user(
    user_id: uuid.UUID, body: UpdateUserBody, request: Request, principal: Principal = Depends(require_admin)
) -> Response:
    """Change a user's name, role or active flag (404 for another tenant's user)."""
    return await _auth(
        request, principal, "PATCH", f"/users/{user_id}", json=body.model_dump(exclude_unset=True)
    )


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def deactivate_user(
    user_id: uuid.UUID, request: Request, principal: Principal = Depends(require_admin)
) -> Response:
    """Deactivate a user (accounts are never hard-deleted)."""
    return await _auth(request, principal, "DELETE", f"/users/{user_id}")
