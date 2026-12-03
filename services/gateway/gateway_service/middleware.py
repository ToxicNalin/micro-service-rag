"""Gateway middleware (pure ASGI, so streamed SSE responses are not buffered).

SecurityHeadersMiddleware adds the security headers to every response; BodySizeLimitMiddleware
refuses oversized request bodies before the app buffers them.
"""

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from gateway_service.config import get_settings

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)

# FastAPI's Swagger UI / ReDoc pages load their bundle from jsDelivr and start it with an inline script.
# Only these pages get this policy; the app itself keeps the strict one above.
DOCS_PATHS = ("/docs", "/redoc")
DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def security_headers_for(path: str, *, docs: bool = True) -> dict[str, str]:
    """The security headers for a request path (the docs pages, while they are served, get their own CSP)."""
    # /docs/oauth2-redirect belongs to Swagger too
    if docs and (path in DOCS_PATHS or path.startswith("/docs/")):
        return {**SECURITY_HEADERS, "Content-Security-Policy": DOCS_CONTENT_SECURITY_POLICY}
    return SECURITY_HEADERS


class SecurityHeadersMiddleware:
    """Pure ASGI middleware that adds the security headers to every HTTP response."""

    def __init__(self, app: ASGIApp, *, docs: bool = True) -> None:
        """Wrap an ASGI app; `docs=False` when the app serves no API docs (production)."""
        self.app = app
        self.docs = docs

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI call."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        extra = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in security_headers_for(scope["path"], docs=self.docs).items()
        ]
        names = {k for k, _ in extra}

        async def send_wrapper(message: Message) -> None:
            """Add the headers when the response starts (replacing any set by the app)."""
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in names]
                message["headers"] = headers + extra
            await send(message)

        await self.app(scope, receive, send_wrapper)


MB = 1024 * 1024
MAX_BODY_BYTES = MB  # every request except an upload: the JSON bodies are a few KB
UPLOAD_ROUTE = ("POST", "/api/documents")
UPLOAD_FILES_AT_LIMIT = 4  # an upload carries up to 4 files of MAX_UPLOAD_MB, plus 1 MB for the form


def body_limit_for(method: str, path: str) -> tuple[int, str]:
    """The largest request body accepted for a route, and the 413 message for a larger one."""
    if (method, path.rstrip("/")) == UPLOAD_ROUTE:
        file_mb = get_settings().max_upload_mb
        total_mb = UPLOAD_FILES_AT_LIMIT * file_mb
        detail = (
            f"upload is larger than {total_mb} MB in total (files may be up to {file_mb} MB each); "
            "send fewer files at a time"
        )
        return total_mb * MB + MB, detail
    return MAX_BODY_BYTES, "request body is too large"


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers") or []:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodySizeLimitMiddleware:
    """Pure ASGI middleware: 413 for a request body over its route's limit (see body_limit_for).

    Starlette reads a whole body (spooling uploads to disk) before any route code or auth check runs,
    so the limit is enforced here: a declared Content-Length over the limit is refused without reading
    the body, and a body without one (chunked) is counted as it arrives and cut off once it is over.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an ASGI app."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI call."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit, detail = body_limit_for(scope["method"], scope["path"])
        declared = _content_length(scope)
        if declared is not None and declared > limit:
            await JSONResponse({"detail": detail}, status_code=413)(scope, receive, send)
            return
        received = 0

        async def limited_receive() -> Message:
            """Pass body chunks through, counting them; 413 as soon as the total is over the limit."""
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # raised inside the app's body parsing; FastAPI re-raises an HTTPException unchanged
                    raise HTTPException(status_code=413, detail=detail)
            return message

        await self.app(scope, limited_receive, send)
