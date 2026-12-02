"""Step 5.3: the gateway's documents proxy, with a MockTransport standing in for ingestion."""

import asyncio
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service.clients import ServiceClients

DOC_ID = str(uuid.uuid4())
JOB_ID = str(uuid.uuid4())


class Ingestion:
    """Mock ingestion: answers with a preset (status, body) per (method, path) and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: dict[tuple[str, str], tuple[int, Any]] = {}
        self.unreachable = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        code, body = self.answers.get((request.method, request.url.path), (404, {"detail": "Not Found"}))
        if code == 204:
            return httpx.Response(204)
        if isinstance(body, str):
            return httpx.Response(code, text=body, headers={"content-type": "text/plain"})
        return httpx.Response(code, json=body)


@pytest.fixture
def ingestion() -> Ingestion:
    return Ingestion()


@pytest.fixture
def gateway(
    monkeypatch: pytest.MonkeyPatch,
    ingestion: Ingestion,
    fake_redis: Any,
    use_local_verifier: Any,
    tmp_path: Path,
) -> Iterator[TestClient]:
    monkeypatch.setenv("AUTH_URL", "http://auth")
    monkeypatch.setenv("INGESTION_URL", "http://ingestion:8001")
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    gateway_config.get_settings.cache_clear()
    transport = httpx.MockTransport(ingestion.handler)
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=transport))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    with TestClient(gateway_main.create_app()) as client:
        yield client
    gateway_config.get_settings.cache_clear()


@pytest.fixture
def admin(make_token: Callable[..., str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(role='admin')}"}


@pytest.fixture
def member(make_token: Callable[..., str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(user_id='user-2', role='member')}"}


def _parse_multipart(request: httpx.Request) -> list[tuple[str, str | None, bytes, str | None]]:
    """Parse a forwarded multipart body the way ingestion (Starlette) will: (field, filename, data, type)."""

    async def parse() -> list[tuple[str, str | None, bytes, str | None]]:
        body = request.content
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/documents",
            "headers": [(b"content-type", request.headers["content-type"].encode("latin-1"))],
        }

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

        form = await StarletteRequest(scope, receive).form()
        out = []
        for key, value in form.multi_items():
            assert not isinstance(value, str), f"{key} was sent as a text field"
            out.append((key, value.filename, await value.read(), value.content_type))
        await form.close()
        return out

    return asyncio.run(parse())


# ---------- upload ----------


def test_upload_is_forwarded_as_multipart_with_same_filenames(
    gateway: TestClient, ingestion: Ingestion, admin: dict[str, str]
) -> None:
    accepted = {"jobs": [{"job_id": JOB_ID, "document_id": DOC_ID, "filename": "manual.pdf"}]}
    ingestion.answers[("POST", "/documents")] = (202, accepted)
    files = [
        ("files", ("manual.pdf", b"%PDF-1.4 fake bytes", "application/pdf")),
        ("files", ("Résumé notes.md", "# Héllo\nwörld".encode(), "text/markdown")),
    ]
    resp = gateway.post("/api/documents", files=files, headers={**admin, "X-Request-ID": "upload-1"})
    assert resp.status_code == 202 and resp.json() == accepted

    (fwd,) = ingestion.requests
    assert fwd.method == "POST" and str(fwd.url) == "http://ingestion:8001/documents"
    assert fwd.headers["Authorization"] == admin["Authorization"]  # zero trust: ingestion re-verifies it
    assert fwd.headers["X-Request-ID"] == "upload-1"
    assert fwd.headers["X-Forwarded-For"] == "testclient"
    assert fwd.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert _parse_multipart(fwd) == [
        ("files", "manual.pdf", b"%PDF-1.4 fake bytes", "application/pdf"),
        ("files", "Résumé notes.md", "# Héllo\nwörld".encode(), "text/markdown"),
    ]


def test_file_over_max_upload_mb_is_413_at_the_gateway(
    gateway: TestClient, ingestion: Ingestion, admin: dict[str, str]
) -> None:
    one_mb = 1024 * 1024
    files = [
        ("files", ("ok.txt", b"a" * one_mb, "text/plain")),  # exactly the limit: fine on its own
        ("files", ("big.txt", b"a" * (one_mb + 1), "text/plain")),
    ]
    resp = gateway.post("/api/documents", files=files, headers=admin)
    assert resp.status_code == 413
    assert resp.json() == {"detail": "big.txt: file is larger than 1 MB"}
    assert ingestion.requests == []  # one file too big: nothing is forwarded

    ingestion.answers[("POST", "/documents")] = (202, {"jobs": []})
    exact = gateway.post("/api/documents", files=[files[0]], headers=admin)
    assert exact.status_code == 202 and len(ingestion.requests) == 1


def test_member_upload_is_403_without_calling_ingestion(
    gateway: TestClient, ingestion: Ingestion, member: dict[str, str]
) -> None:
    resp = gateway.post("/api/documents", files=[("files", ("a.txt", b"hi", "text/plain"))], headers=member)
    assert resp.status_code == 403 and resp.json() == {"detail": "insufficient role"}
    assert ingestion.requests == []


def test_upload_needs_a_token_and_a_file(
    gateway: TestClient, ingestion: Ingestion, admin: dict[str, str]
) -> None:
    assert (
        gateway.post("/api/documents", files=[("files", ("a.txt", b"hi", "text/plain"))]).status_code == 401
    )
    assert gateway.post("/api/documents", headers=admin).status_code == 422
    assert ingestion.requests == []


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (415, {"detail": "a.exe: unsupported file type (allowed: docx, md, markdown, pdf, txt)"}),
        (409, {"detail": "document limit reached (200 per organization)"}),
        (400, {"detail": "a.txt: file is empty"}),
    ],
)
def test_upload_relays_ingestion_errors(
    gateway: TestClient, ingestion: Ingestion, admin: dict[str, str], code: int, body: dict[str, str]
) -> None:
    ingestion.answers[("POST", "/documents")] = (code, body)
    resp = gateway.post("/api/documents", files=[("files", ("a.txt", b"x", "text/plain"))], headers=admin)
    assert resp.status_code == code and resp.json() == body


def test_swagger_shows_file_pickers_for_upload(gateway: TestClient) -> None:
    spec = gateway.get("/openapi.json").json()
    schema = spec["paths"]["/api/documents"]["post"]["requestBody"]["content"]["multipart/form-data"][
        "schema"
    ]
    files = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]["properties"]["files"]
    assert files["type"] == "array" and files["items"] == {"type": "string", "format": "binary"}


# ---------- list / get / delete / job ----------


DOC = {"id": DOC_ID, "filename": "manual.pdf", "status": "ready", "chunk_count": 12}
JOB = {"id": JOB_ID, "document_id": DOC_ID, "status": "done"}


@pytest.mark.parametrize(
    ("method", "path", "upstream_path", "code", "body"),
    [
        ("GET", "/api/documents", "/documents", 200, [DOC]),
        ("GET", f"/api/documents/{DOC_ID}", f"/documents/{DOC_ID}", 200, DOC),
        ("GET", f"/api/documents/{DOC_ID}", f"/documents/{DOC_ID}", 404, {"detail": "document not found"}),
        ("DELETE", f"/api/documents/{DOC_ID}", f"/documents/{DOC_ID}", 204, None),
        ("DELETE", f"/api/documents/{DOC_ID}", f"/documents/{DOC_ID}", 404, {"detail": "document not found"}),
        ("GET", f"/api/jobs/{JOB_ID}", f"/jobs/{JOB_ID}", 200, JOB),
        ("GET", f"/api/jobs/{JOB_ID}", f"/jobs/{JOB_ID}", 404, {"detail": "job not found"}),
        ("GET", "/api/documents", "/documents", 500, "Internal Server Error"),
    ],
)
def test_routes_are_relayed_with_upstream_status(
    gateway: TestClient,
    ingestion: Ingestion,
    admin: dict[str, str],
    method: str,
    path: str,
    upstream_path: str,
    code: int,
    body: Any,
) -> None:
    ingestion.answers[(method, upstream_path)] = (code, body)
    resp = gateway.request(method, path, headers=admin)
    assert resp.status_code == code
    if code == 204:
        assert resp.content == b""
    elif isinstance(body, str):
        assert resp.json() == {"detail": body}
    else:
        assert resp.json() == body
    (fwd,) = ingestion.requests
    assert (fwd.method, fwd.url.path) == (method, upstream_path)
    assert fwd.headers["Authorization"] == admin["Authorization"]


def test_member_can_read_but_not_delete(
    gateway: TestClient, ingestion: Ingestion, member: dict[str, str]
) -> None:
    ingestion.answers[("GET", "/documents")] = (200, [DOC])
    ingestion.answers[("GET", f"/documents/{DOC_ID}")] = (200, DOC)
    ingestion.answers[("GET", f"/jobs/{JOB_ID}")] = (200, JOB)
    assert gateway.get("/api/documents", headers=member).status_code == 200
    assert gateway.get(f"/api/documents/{DOC_ID}", headers=member).status_code == 200
    assert gateway.get(f"/api/jobs/{JOB_ID}", headers=member).status_code == 200
    calls = len(ingestion.requests)
    resp = gateway.delete(f"/api/documents/{DOC_ID}", headers=member)
    assert resp.status_code == 403 and len(ingestion.requests) == calls


@pytest.mark.parametrize("path", ["/api/documents", f"/api/documents/{DOC_ID}", f"/api/jobs/{JOB_ID}"])
def test_reads_need_a_token(gateway: TestClient, ingestion: Ingestion, path: str) -> None:
    assert gateway.get(path).status_code == 401
    assert ingestion.requests == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/documents/not-a-uuid"),
        ("DELETE", "/api/documents/..%2F..%2Fusers"),
        ("GET", "/api/jobs/1"),
    ],
)
def test_ids_must_be_uuids(
    gateway: TestClient, ingestion: Ingestion, admin: dict[str, str], method: str, path: str
) -> None:
    assert gateway.request(method, path, headers=admin).status_code in (404, 422)
    assert ingestion.requests == []


def test_ingestion_down_is_503(gateway: TestClient, ingestion: Ingestion, admin: dict[str, str]) -> None:
    ingestion.unreachable = True
    resp = gateway.get("/api/documents", headers=admin)
    assert resp.status_code == 503 and resp.json() == {"detail": "ingestion unavailable"}
    upload = gateway.post("/api/documents", files=[("files", ("a.txt", b"hi", "text/plain"))], headers=admin)
    assert upload.status_code == 503
