"""HTTP clients for the internal services. Calls on behalf of a user forward that user's JWT (zero trust)."""

import logging
from typing import Any

import httpx
from fastapi import Response
from fastapi.responses import JSONResponse

from common.logging import get_request_id
from common.security import Principal, forward_headers
from gateway_service.config import Settings

log = logging.getLogger(__name__)

SERVICES = ("auth", "ingestion", "retrieval")


class UpstreamError(Exception):
    """An internal service could not be reached or failed; the gateway answers 503."""

    def __init__(self, service: str, detail: str | None = None) -> None:
        """Record which service failed."""
        super().__init__(detail or f"{service} unavailable")
        self.service = service


class ServiceClients:
    """One shared async HTTP client plus the base URL of every internal service."""

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Create the HTTP client; tests pass an httpx.MockTransport or httpx.ASGITransport."""
        self.settings = settings
        self.base_urls = {
            "auth": settings.auth_url.rstrip("/"),
            "ingestion": settings.ingestion_url.rstrip("/"),
            "retrieval": settings.retrieval_url.rstrip("/"),
        }
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5), transport=transport)

    async def request(
        self,
        service: str,
        method: str,
        path: str,
        *,
        principal: Principal | None = None,
        client_ip: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Call a service, adding X-Request-ID, the user's token and X-Forwarded-For.

        Network errors become UpstreamError (the gateway answers 503).
        """
        if service not in self.base_urls:
            raise ValueError(f"unknown service {service!r}")
        headers: dict[str, str] = {"X-Request-ID": get_request_id()}
        if principal is not None:
            headers.update(forward_headers(principal))
        if client_ip:
            headers["X-Forwarded-For"] = client_ip
        headers.update(kwargs.pop("headers", None) or {})
        try:
            return await self.http.request(
                method, f"{self.base_urls[service]}{path}", headers=headers, **kwargs
            )
        except httpx.TransportError as exc:
            log.warning(
                "upstream unreachable", extra={"service": service, "path": path, "error": type(exc).__name__}
            )
            raise UpstreamError(service) from exc

    async def search(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        """POST retrieval /search; any non-2xx answer is an UpstreamError."""
        resp = await self.request("retrieval", "POST", "/search", principal=principal, json=payload)
        if not resp.is_success:
            log.warning("search failed", extra={"status": resp.status_code})
            raise UpstreamError("retrieval")
        return resp.json()

    async def cache_lookup(
        self, principal: Principal, question: str, doc_ids: list[str] | None
    ) -> dict[str, Any] | None:
        """POST retrieval /cache/lookup; None on ANY error, because the cache must never break chat."""
        try:
            resp = await self.request(
                "retrieval",
                "POST",
                "/cache/lookup",
                principal=principal,
                json={"question": question, "doc_ids": doc_ids},
            )
            if not resp.is_success:
                log.warning("cache lookup failed", extra={"status": resp.status_code})
                return None
            return resp.json()
        except Exception as exc:
            log.warning("cache lookup failed", extra={"error": type(exc).__name__})
            return None

    async def cache_store(self, principal: Principal, payload: dict[str, Any]) -> None:
        """POST retrieval /cache/store; failures are logged and swallowed."""
        try:
            resp = await self.request("retrieval", "POST", "/cache/store", principal=principal, json=payload)
            if not resp.is_success:
                log.warning("cache store failed", extra={"status": resp.status_code})
        except Exception as exc:
            log.warning("cache store failed", extra={"error": type(exc).__name__})

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self.http.aclose()


def relay(resp: httpx.Response) -> Response:
    """Turn an upstream response into a FastAPI response with the same status code."""
    if resp.status_code == 204:
        return Response(status_code=204)
    content_type = resp.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            return JSONResponse(resp.json(), status_code=resp.status_code)
        except ValueError:
            pass
    return JSONResponse({"detail": resp.text[:500]}, status_code=resp.status_code)
