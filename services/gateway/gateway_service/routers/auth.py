"""Public auth routes. The refresh token stays in an httpOnly cookie; the browser gets the access token."""

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from common.security import Principal, get_principal
from gateway_service.clients import ServiceClients, UpstreamError, relay
from gateway_service.config import get_settings
from gateway_service.ratelimit import client_ip, login_rate_limit

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])

REFRESH_COOKIE = "docmind_refresh"
COOKIE_PATH = "/api/auth"  # the browser sends the refresh token to these routes only
NO_STORE = {"Cache-Control": "no-store"}  # token responses must never be cached (RFC 6749 §5.1)


class _Body(BaseModel):
    """Request bodies forbid extra fields, so a stray tenant_id is a 422 (I1). Auth checks the values."""

    model_config = ConfigDict(extra="forbid")


class RegisterBody(_Body):
    """Sign up a new organization and its first (admin) user."""

    tenant_name: str = Field(examples=["Acme Inc"])
    full_name: str = Field(examples=["Ada Admin"])
    email: str = Field(examples=["ada@acme.example"])
    password: str = Field(examples=["correct-horse-battery-42"])


class LoginBody(_Body):
    """Email and password login."""

    email: str = Field(examples=["ada@acme.example"])
    password: str = Field(examples=["correct-horse-battery-42"])


class ChangePasswordBody(_Body):
    """Change the caller's own password."""

    current_password: str
    new_password: str


class AccessToken(BaseModel):
    """What the browser gets: the access token only (the refresh token is in the cookie)."""

    access_token: str
    token_type: str = "bearer"  # noqa: S105 - the OAuth token type, not a secret
    expires_in: int


def set_refresh_cookie(response: Response, token: str, max_age: int, secure: bool) -> None:
    """Set `docmind_refresh`: HttpOnly, SameSite=Strict, Path=/api/auth, Secure if configured."""
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=max_age,
        path=COOKIE_PATH,
        secure=secure,
        httponly=True,
        samesite="strict",
    )


def clear_refresh_cookie(response: Response) -> None:
    """Expire `docmind_refresh` (same name, path and flags, so the browser drops it)."""
    response.delete_cookie(
        REFRESH_COOKIE,
        path=COOKIE_PATH,
        secure=get_settings().cookie_secure,
        httponly=True,
        samesite="strict",
    )


async def _call_auth(
    request: Request,
    method: str,
    path: str,
    *,
    principal: Principal | None = None,
    json: dict | None = None,
) -> httpx.Response:
    """Call the auth service with the caller's IP and User-Agent (auth stores them with refresh tokens)."""
    clients: ServiceClients = request.app.state.clients
    user_agent = request.headers.get("user-agent")
    return await clients.request(
        "auth",
        method,
        path,
        principal=principal,
        client_ip=client_ip(request),
        headers={"User-Agent": user_agent} if user_agent else None,
        json=json,
    )


def _token_response(upstream: httpx.Response) -> Response:
    """Turn auth's token response into {access_token, token_type, expires_in} plus the refresh cookie."""
    if not upstream.is_success:
        return relay(upstream)
    try:
        data = upstream.json()
        body = {name: data[name] for name in ("access_token", "token_type", "expires_in")}
        refresh_token = data["refresh_token"]
    except (ValueError, KeyError, TypeError) as exc:
        log.error("malformed token response from auth", extra={"status": upstream.status_code})
        raise UpstreamError("auth") from exc
    response = JSONResponse(body, status_code=upstream.status_code, headers=NO_STORE)
    settings = get_settings()
    set_refresh_cookie(
        response, refresh_token, settings.refresh_token_ttl_days * 86400, settings.cookie_secure
    )
    return response


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=AccessToken,
    dependencies=[Depends(login_rate_limit)],
)
async def register(body: RegisterBody, request: Request) -> Response:
    """Create an organization and its first admin; sets the refresh cookie and returns the access token."""
    return _token_response(await _call_auth(request, "POST", "/auth/register", json=body.model_dump()))


@router.post("/login", response_model=AccessToken, dependencies=[Depends(login_rate_limit)])
async def login(body: LoginBody, request: Request) -> Response:
    """Log in; sets the refresh cookie and returns the access token."""
    return _token_response(await _call_auth(request, "POST", "/auth/login", json=body.model_dump()))


@router.post("/refresh", response_model=AccessToken)
async def refresh(request: Request) -> Response:
    """Rotate the refresh cookie and return a new access token. The browser sends the cookie by itself."""
    token = request.cookies.get(REFRESH_COOKIE)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing refresh token")
    upstream = await _call_auth(request, "POST", "/auth/refresh", json={"refresh_token": token})
    if upstream.is_client_error:
        # The cookie is invalid, expired, reused or belongs to a disabled account: the session is over.
        # Only auth's 401 detail is relayed; a 422 would echo the cookie value back into the body.
        response = (
            relay(upstream)
            if upstream.status_code == status.HTTP_401_UNAUTHORIZED
            else JSONResponse({"detail": "invalid refresh token"}, status_code=status.HTTP_401_UNAUTHORIZED)
        )
        clear_refresh_cookie(response)
        return response
    return _token_response(upstream)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    """Revoke the refresh token (if there is a cookie) and clear the cookie. Always 204."""
    token = request.cookies.get(REFRESH_COOKIE)
    if token:
        try:
            upstream = await _call_auth(request, "POST", "/auth/logout", json={"refresh_token": token})
            if upstream.status_code != status.HTTP_204_NO_CONTENT:
                log.warning("logout: auth did not revoke the token", extra={"status": upstream.status_code})
        except UpstreamError:
            log.warning("logout: auth unreachable; cookie cleared, the token stays valid until it expires")
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_refresh_cookie(response)
    return response


@router.get("/me")
async def me(request: Request, principal: Principal = Depends(get_principal)) -> Response:
    """The caller and their tenant: `{user: {...}, tenant: {...}}`."""
    return relay(await _call_auth(request, "GET", "/auth/me", principal=principal))


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    # it checks the current password, so it gets the login limit: a stolen access token can't brute-force it
    dependencies=[Depends(login_rate_limit)],
)
async def change_password(
    body: ChangePasswordBody, request: Request, principal: Principal = Depends(get_principal)
) -> Response:
    """Change the caller's password. Auth revokes all of the user's refresh tokens, so clear the cookie."""
    upstream = await _call_auth(
        request, "POST", "/auth/change-password", principal=principal, json=body.model_dump()
    )
    response = relay(upstream)
    if upstream.status_code == status.HTTP_204_NO_CONTENT:
        clear_refresh_cookie(response)
    return response
