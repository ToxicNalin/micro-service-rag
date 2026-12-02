"""Retrieval service app: tenant-scoped hybrid search and the semantic cache."""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from common import embeddings, vectorstore
from common.logging import RequestIdMiddleware, configure_logging, unhandled_exception_handler
from common.settings import check_production_secrets
from retrieval_service import search
from retrieval_service.config import get_settings
from retrieval_service.routers import cache as cache_router
from retrieval_service.routers import search as search_router

log = logging.getLogger("retrieval_service")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Wait for Qdrant, load the embedding models and the reranker, and make sure both collections exist."""
    settings = get_settings()
    check_production_secrets(settings)
    await anyio.to_thread.run_sync(vectorstore.wait_for_qdrant)
    log.info("loading embedding models and the reranker (first start downloads the reranker)")
    await anyio.to_thread.run_sync(embeddings.warmup)
    await anyio.to_thread.run_sync(search.reranker)
    dim = await anyio.to_thread.run_sync(embeddings.dense_dim)
    await anyio.to_thread.run_sync(vectorstore.ensure_chunks_collection, dim)
    await anyio.to_thread.run_sync(vectorstore.ensure_cache_collection, dim)
    log.info(
        "retrieval service starting",
        extra={
            "environment": settings.environment,
            "dense_dim": dim,
            "collections": [settings.chunks_collection, settings.cache_collection],
        },
    )
    yield
    log.info("retrieval service stopping")


def _qdrant_ok() -> bool:
    try:
        vectorstore.client().get_collections()
        return True
    except Exception:
        log.warning("qdrant ping failed", exc_info=True)
        return False


def create_app() -> FastAPI:
    """Build the retrieval FastAPI app."""
    # read straight from the environment: settings validation must not run at import time
    configure_logging(os.getenv("SERVICE_NAME", "retrieval"), os.getenv("LOG_LEVEL", "INFO"))
    app = FastAPI(title="DocMind retrieval", lifespan=lifespan)
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(Exception, unhandled_exception_handler)
    app.include_router(search_router.router)
    app.include_router(cache_router.router)

    @app.get("/health")
    async def health() -> JSONResponse:
        """Liveness plus Qdrant reachability; 503 if Qdrant is down."""
        qdrant_ok = await anyio.to_thread.run_sync(_qdrant_ok)
        return JSONResponse(
            {"status": "ok", "qdrant": "ok" if qdrant_ok else "down"},
            status_code=200 if qdrant_ok else 503,
        )

    return app


app = create_app()
