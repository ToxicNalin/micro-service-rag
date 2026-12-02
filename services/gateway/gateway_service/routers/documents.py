"""Documents proxy. The gateway checks the role and the size limit; ingestion checks the token again."""

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status

from common.security import Principal, get_principal, require_admin
from gateway_service.clients import ServiceClients, relay
from gateway_service.config import get_settings
from gateway_service.ratelimit import client_ip

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["documents"])

MB = 1024 * 1024
READ_CHUNK = MB


async def read_upload_limited(file: UploadFile, max_bytes: int) -> bytes:
    """Read an upload in 1 MB chunks; 413 as soon as it is larger than max_bytes."""
    parts: list[bytes] = []
    total = 0
    while chunk := await file.read(READ_CHUNK):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"{file.filename or 'upload'}: file is larger than {max_bytes // MB} MB",
            )
        parts.append(chunk)
    return b"".join(parts)


async def _ingestion(
    request: Request, principal: Principal, method: str, path: str, **kwargs: Any
) -> Response:
    """Forward to ingestion with the caller's token and relay the answer (status code included)."""
    clients: ServiceClients = request.app.state.clients
    upstream = await clients.request(
        "ingestion", method, path, principal=principal, client_ip=client_ip(request), **kwargs
    )
    return relay(upstream)


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED)
async def upload(
    request: Request,
    # format=binary makes Swagger UI show a file picker per item (see ingestion's upload route)
    files: list[UploadFile] = File(..., json_schema_extra={"items": {"type": "string", "format": "binary"}}),
    principal: Principal = Depends(require_admin),
) -> Response:
    """Upload one or more files (admins only); answers 202 with a job per file."""
    max_bytes = get_settings().max_upload_mb * MB
    parts = []
    for file in files:  # check every file before forwarding anything
        data = await read_upload_limited(file, max_bytes)
        parts.append(("files", (file.filename or "", data, file.content_type or "application/octet-stream")))
    log.info("forwarding upload", extra={"files": len(parts), "bytes": sum(len(p[1][1]) for p in parts)})
    return await _ingestion(request, principal, "POST", "/documents", files=parts)


@router.get("/documents")
async def list_documents(request: Request, principal: Principal = Depends(get_principal)) -> Response:
    """The tenant's documents, newest first."""
    return await _ingestion(request, principal, "GET", "/documents")


@router.get("/documents/{document_id}")
async def get_document(
    document_id: uuid.UUID, request: Request, principal: Principal = Depends(get_principal)
) -> Response:
    """One document of the tenant (404 for anyone else's)."""
    return await _ingestion(request, principal, "GET", f"/documents/{document_id}")


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID, request: Request, principal: Principal = Depends(require_admin)
) -> Response:
    """Delete a document, its chunks and its jobs (admins only)."""
    return await _ingestion(request, principal, "DELETE", f"/documents/{document_id}")


@router.get("/jobs/{job_id}")
async def get_job(
    job_id: uuid.UUID, request: Request, principal: Principal = Depends(get_principal)
) -> Response:
    """An ingestion job's status: queued → parsing → embedding → indexing → done (or failed)."""
    return await _ingestion(request, principal, "GET", f"/jobs/{job_id}")
