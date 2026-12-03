"""Gateway app: the only public entry point. Serves the UI, checks tokens and forwards to the services."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio.to_thread
import redis.asyncio as redis_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from redis.exceptions import RedisError

from common.logging import RequestIdMiddleware, configure_logging, unhandled_exception_handler
from common.security import get_verifier
from common.settings import check_production_secrets
from gateway_service.clients import ServiceClients, UpstreamError
from gateway_service.config import Settings, get_settings
from gateway_service.llm import build_llm
from gateway_service.memory import ChatMemory
from gateway_service.middleware import (
    BodySizeLimitMiddleware,
    SecurityHeadersMiddleware,
    security_headers_for,
)
from gateway_service.routers import admin, auth, chat, documents, health, sessions, users

log = logging.getLogger("gateway_service")

JWKS_WARMUP_ATTEMPTS = 10
JWKS_WARMUP_DELAY_S = 2.0


def build_clients(settings: Settings) -> ServiceClients:
    """Create the internal-service HTTP clients (tests replace this to inject a mock transport)."""
    return ServiceClients(settings)


def build_redis(settings: Settings) -> redis_asyncio.Redis:
    """Create the Redis client; no connection is made until the first command."""
    return redis_asyncio.from_url(settings.redis_url, decode_responses=True)


async def _warm_jwks() -> None:
    """Fetch auth's public keys early so the first user request doesn't wait (best effort)."""
    jwks_client = get_verifier().jwks_client
    if jwks_client is None:  # a static public key is configured (tests)
        return
    for attempt in range(1, JWKS_WARMUP_ATTEMPTS + 1):
        try:
            await anyio.to_thread.run_sync(jwks_client.get_jwk_set)
            log.info("JWKS loaded", extra={"attempt": attempt})
            return
        except Exception as exc:
            log.warning("JWKS not reachable yet", extra={"attempt": attempt, "error": type(exc).__name__})
            if attempt < JWKS_WARMUP_ATTEMPTS:
                await asyncio.sleep(JWKS_WARMUP_DELAY_S)
    log.warning("starting without a warm JWKS cache; keys will be fetched on first use")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create the service clients, Redis, chat memory and both LLMs, warm the JWKS; close them on shutdown."""
    settings = get_settings()
    check_production_secrets(settings)
    app.state.settings = settings
    app.state.clients = build_clients(settings)
    app.state.redis = build_redis(settings)
    app.state.memory = ChatMemory(app.state.redis, settings.history_max_messages)
    app.state.answer_llm = build_llm(settings, settings.llm_model)
    app.state.planner_llm = build_llm(settings, settings.planner_model)
    if settings.llm_provider.strip().lower() == "anthropic" and not settings.anthropic_api_key:
        log.warning("ANTHROPIC_API_KEY is empty: answers fail (and the planner falls back) until it is set")
    await _warm_jwks()
    log.info(
        "gateway starting",
        extra={
            "environment": settings.environment,
            "llm_provider": settings.llm_provider,
            "llm_model": settings.llm_model,
            "planner_model": settings.planner_model,
        },
    )
    try:
        yield
    finally:
        await app.state.clients.aclose()
        await app.state.redis.aclose()
        log.info("gateway stopping")


async def _upstream_error(request: Request, exc: Exception) -> JSONResponse:
    service = getattr(exc, "service", "upstream")
    return JSONResponse({"detail": f"{service} unavailable"}, status_code=503)


async def _redis_error(request: Request, exc: Exception) -> JSONResponse:
    # chat memory and rate limits live in Redis: an outage is a 503, like any other unavailable dependency
    log.warning("redis unavailable", extra={"error": type(exc).__name__, "path": request.url.path})
    return JSONResponse({"detail": "redis unavailable"}, status_code=503)


async def _unhandled_error(request: Request, exc: Exception) -> Response:
    # Starlette runs this handler outside all middleware, so add the security headers here too.
    response = await unhandled_exception_handler(request, exc)
    response.headers.update(security_headers_for(request.url.path, docs=request.app.docs_url is not None))
    return response


def create_app() -> FastAPI:
    """Build the gateway FastAPI app."""
    # read straight from the environment: settings validation must not run at import time
    configure_logging(os.getenv("SERVICE_NAME", "gateway"), os.getenv("LOG_LEVEL", "INFO"))
    # No API docs in production: Swagger UI and ReDoc need a weaker CSP (middleware.DOCS_PATHS).
    docs = os.getenv("ENVIRONMENT", "development").strip().lower() != "production"
    app = FastAPI(
        title="DocMind gateway",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    # the last one added runs first: request ID → security headers → body-size limit → the app
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware, docs=docs)
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(UpstreamError, _upstream_error)
    app.add_exception_handler(RedisError, _redis_error)
    app.add_exception_handler(Exception, _unhandled_error)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(documents.router)
    app.include_router(sessions.router)
    app.include_router(chat.router)
    app.include_router(admin.router)

    static_dir = Path(os.getenv("STATIC_DIR", "static"))
    if static_dir.is_dir():  # mounted last, so every API route wins over a file path
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return app


app = create_app()
