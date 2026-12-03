"""Step 7.3: security review pass.

Where each checklist item is tested:
- All request models forbid extra fields: test_tenant_isolation.py (I1, through every app's OpenAPI schema).
- Generic 500 with no stack trace (T): test_unhandled_errors_are_generic, for all four services.
- No passwords, password hashes or tokens in the logs (T): test_auth_flow_logs_hold_no_secrets.
- Production refuses `change-me` secrets (T): test_production_refuses_* (every service).
- Refresh cookie flags and COOKIE_SECURE: test_gateway_auth.py.
- CSP and security headers, no inline scripts: test_gateway_basics.py and test_frontend_shell.py; the API
  docs, which need a weaker CSP, are off in production: test_gateway_serves_no_api_docs_in_production.
- Only the gateway port is public: test_only_the_gateway_port_is_published_publicly.
- Uploads: test_ingestion_api.py and test_gateway_documents.py (filename, type allowlist, per-file size);
  the whole request body is capped here (test_*_body_*).
- Rate limits: test_gateway_auth.py (login/register) and test_gateway_pipeline.py (chat/ask);
  change-password here.
"""

import asyncio
import itertools
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth_service import config as auth_config
from auth_service import db as auth_db
from auth_service import keys
from auth_service import main as auth_main
from auth_service.models import Base
from common import vectorstore
from common.logging import JsonFormatter
from common.security import JWTVerifier, set_verifier
from common.settings import DB_PASSWORD_ENV_VARS, check_production_secrets, clear_settings_caches
from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service import ratelimit
from gateway_service.clients import ServiceClients
from gateway_service.routers.auth import REFRESH_COOKIE
from ingestion_service import config as ingestion_config
from ingestion_service import main as ingestion_main
from retrieval_service import config as retrieval_config
from retrieval_service import main as retrieval_main
from tests.conftest import TEST_AUDIENCE, TEST_ISSUER

ROOT = Path(__file__).resolve().parents[2]
MB = 1024 * 1024

APPS: dict[str, Callable[[], FastAPI]] = {
    "auth": auth_main.create_app,
    "ingestion": ingestion_main.create_app,
    "retrieval": retrieval_main.create_app,
    "gateway": gateway_main.create_app,
}
SETTINGS: dict[str, Any] = {
    "auth": auth_config.get_settings,
    "ingestion": ingestion_config.get_settings,
    "retrieval": retrieval_config.get_settings,
    "gateway": gateway_config.get_settings,
}

ADMIN_EMAIL = "ada@acme.example"
MEMBER_EMAIL = "bob@acme.example"
ADMIN_PASSWORD = "Granite-Harbor-7351"
WRONG_PASSWORD = "Velvet-Comet-2648"
MEMBER_PASSWORD = "Copper-Meadow-9182"
NEW_PASSWORD = "Silent-Orchard-4407"
ADMIN = {
    "tenant_name": "Acme Inc",
    "full_name": "Ada Admin",
    "email": ADMIN_EMAIL,
    "password": ADMIN_PASSWORD,
}


def _clear_caches() -> None:
    clear_settings_caches()
    for get_settings in SETTINGS.values():
        get_settings.cache_clear()


# ---------- log capture ----------


class JsonLines(logging.Handler):
    """Every log record as the JSON line a service writes (extra fields and tracebacks included)."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(JsonFormatter("test"))
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def entries(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines]


@contextmanager
def captured_logs() -> Iterator[JsonLines]:
    """Capture all logs at DEBUG, the most verbose LOG_LEVEL a deployment can choose."""
    handler = JsonLines()
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


# ---------- generic 500 handler (T) ----------


@pytest.mark.parametrize("service", list(APPS))
def test_unhandled_errors_are_generic(service: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))  # no UI mount in front of the test route
    app = APPS[service]()

    @app.get("/test/boom")
    async def boom() -> None:
        raise RuntimeError("cannot connect: postgresql://auth_user:Hunter2-Secret@postgres/auth_db")

    request_id = f"req-{service}-500"
    with captured_logs() as logs:
        # no lifespan: nothing to connect to, and the route needs nothing
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/test/boom", headers={"X-Request-ID": request_id})

    assert resp.status_code == 500
    assert resp.headers["content-type"] == "application/json"
    assert resp.json() == {"detail": "internal error", "request_id": request_id}
    assert resp.headers["X-Request-ID"] == request_id
    for leak in ("Hunter2-Secret", "Traceback", "RuntimeError", "boom", ".py"):
        assert leak not in resp.text
    if service == "gateway":  # the browser-facing 500 keeps the security headers
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert "default-src 'self'" in resp.headers["Content-Security-Policy"]

    # the details go to the server log instead, under the same request ID
    (error,) = [e for e in logs.entries() if e["logger"] == "common.errors"]
    assert error["request_id"] == request_id and error["path"] == "/test/boom"
    assert "Traceback" in error["exc"] and "RuntimeError" in error["exc"]


# ---------- no secrets in logs (T) ----------


class AuthOnly(httpx.AsyncBaseTransport):
    """Sends http://auth/* to the real auth app in-process and records the paths."""

    def __init__(self, app: Any) -> None:
        self.asgi = httpx.ASGITransport(app=app)
        self.paths: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "auth", f"unexpected upstream call: {request.url}"
        self.paths.append(request.url.path)
        return await self.asgi.handle_async_request(request)


@dataclass
class Stack:
    gateway: TestClient
    auth: AuthOnly
    db_url: str  # sync SQLAlchemy URL of auth's database


@pytest.fixture
def stack(
    monkeypatch: pytest.MonkeyPatch, sqlite_url: str, tmp_path: Path, fake_redis: Any
) -> Iterator[Stack]:
    """The gateway (TestClient, fakeredis) in front of the real auth app on SQLite, both logging at DEBUG."""
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("DATABASE_URL", sqlite_url)
    monkeypatch.setenv("JWT_PRIVATE_KEY_PATH", str(tmp_path / "jwt.pem"))
    monkeypatch.setenv("AUTH_URL", "http://auth")
    monkeypatch.setenv("INGESTION_URL", "http://ingestion")
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    monkeypatch.setattr(ratelimit, "_now", lambda: 1_800_000_010.0)  # one rate-limit window for the test
    _clear_caches()
    auth_db.reset_engine()
    sync_url = sqlite_url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    engine = sa.create_engine(sync_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    # ASGITransport runs no lifespan: do auth's startup here
    keys.init_keys(str(tmp_path / "jwt.pem"))
    set_verifier(JWTVerifier(issuer=TEST_ISSUER, audience=TEST_AUDIENCE, public_key=keys.public_key()))
    auth = AuthOnly(auth_main.create_app())
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=auth))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    with TestClient(gateway_main.create_app()) as client:
        yield Stack(client, auth, sync_url)
    auth_db.reset_engine()
    _clear_caches()


def _refresh_cookie(resp: httpx.Response) -> str:
    jar: SimpleCookie = SimpleCookie()
    jar.load(resp.headers["set-cookie"])
    return jar[REFRESH_COOKIE].value


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _with_cookie(client: TestClient, path: str, cookie: str) -> httpx.Response:
    client.cookies.clear()  # send exactly this cookie, as a browser holding it would
    return client.post(path, headers={"Cookie": f"{REFRESH_COOKIE}={cookie}"})


def test_auth_flow_logs_hold_no_secrets(stack: Stack) -> None:
    gw = stack.gateway
    access: list[str] = []
    refresh: list[str] = []

    def issued(resp: httpx.Response) -> str:
        """Record the access and refresh tokens a successful response handed out; return the access token."""
        assert resp.status_code in (200, 201), resp.text
        access.append(resp.json()["access_token"])
        refresh.append(_refresh_cookie(resp))
        return access[-1]

    def login(email: str, password: str) -> httpx.Response:
        gw.cookies.clear()
        return gw.post("/api/auth/login", json={"email": email, "password": password})

    with captured_logs() as logs:
        admin = issued(gw.post("/api/auth/register", json=ADMIN))
        assert login(ADMIN_EMAIL, WRONG_PASSWORD).status_code == 401
        admin = issued(login(ADMIN_EMAIL, ADMIN_PASSWORD))
        assert gw.get("/api/auth/me", headers=_bearer(admin)).status_code == 200
        issued(_with_cookie(gw, "/api/auth/refresh", refresh[-1]))
        # presenting the rotated token again is reuse: auth logs it and revokes the whole family
        assert _with_cookie(gw, "/api/auth/refresh", refresh[-2]).status_code == 401
        admin = issued(login(ADMIN_EMAIL, ADMIN_PASSWORD))
        member = {"email": MEMBER_EMAIL, "full_name": "Bob", "password": MEMBER_PASSWORD, "role": "member"}
        assert gw.post("/api/users", json=member, headers=_bearer(admin)).status_code == 201
        issued(login(MEMBER_EMAIL, MEMBER_PASSWORD))
        change = {"current_password": ADMIN_PASSWORD, "new_password": NEW_PASSWORD}
        assert gw.post("/api/auth/change-password", json=change, headers=_bearer(admin)).status_code == 204
        issued(login(ADMIN_EMAIL, NEW_PASSWORD))
        assert gw.get("/api/auth/me", headers=_bearer(access[0] + "x")).status_code == 401
        assert _with_cookie(gw, "/api/auth/logout", refresh[-1]).status_code == 204
        assert _with_cookie(gw, "/api/auth/refresh", refresh[-1]).status_code == 401

    engine = sa.create_engine(stack.db_url)
    with engine.connect() as conn:
        password_hashes = list(conn.scalars(sa.text("SELECT password_hash FROM users")))
        token_hashes = list(conn.scalars(sa.text("SELECT token_hash FROM refresh_tokens")))
    engine.dispose()
    assert len(password_hashes) == 2 and len(token_hashes) == len(refresh) == 6

    secrets: dict[str, str] = {}
    for name, password in [
        ("admin password", ADMIN_PASSWORD),
        ("wrong password", WRONG_PASSWORD),
        ("member password", MEMBER_PASSWORD),
        ("new password", NEW_PASSWORD),
    ]:
        secrets[name] = password
    for i, token in enumerate(access):
        secrets[f"access token {i}"] = token
        secrets[f"access token {i} signature"] = token.rsplit(".", 1)[1]
    for i, token in enumerate(refresh):
        secrets[f"refresh token {i}"] = token
    for i, stored in enumerate(password_hashes):
        secrets[f"password hash {i}"] = stored
        secrets[f"password hash {i} digest"] = stored.rsplit("$", 1)[1]
    for i, stored in enumerate(token_hashes):
        secrets[f"refresh token hash {i}"] = stored

    # aiosqlite, the tests' stand-in for asyncpg, logs every statement with its parameters at DEBUG
    # (its own logger, never configured by the services); production uses asyncpg, which does not.
    lines = [line for line in logs.lines if json.loads(line)["logger"] != "aiosqlite"]
    text = "\n".join(lines)
    leaked = [name for name, value in secrets.items() if value in text]
    assert not leaked, f"found in the logs: {leaked}"

    # the capture saw the whole flow: both services' request lines and auth's own events
    entries = [json.loads(line) for line in lines]
    messages = {e["msg"] for e in entries}
    assert {
        "tenant registered",
        "user created",
        "password changed",
        "refresh token reuse detected",
    } <= messages
    assert "POST /api/auth/login 401" in messages and "POST /auth/login 401" in messages
    assert "POST /api/auth/change-password 204" in messages


def test_change_password_has_the_login_rate_limit(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOGIN_RATE_LIMIT_PER_MINUTE", "3")
    gateway_config.get_settings.cache_clear()
    gw = stack.gateway
    admin = gw.post("/api/auth/register", json=ADMIN).json()["access_token"]  # attempt 1 from this IP
    guess = {"current_password": WRONG_PASSWORD, "new_password": NEW_PASSWORD}
    for _ in range(2):  # attempts 2 and 3 reach auth, which rejects the guess
        resp = gw.post("/api/auth/change-password", json=guess, headers=_bearer(admin))
        assert resp.status_code == 400 and resp.json() == {"detail": "current password is incorrect"}

    resp = gw.post("/api/auth/change-password", json=guess, headers=_bearer(admin))
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0
    assert stack.auth.paths.count("/auth/change-password") == 2  # the 4th guess never reached auth


# ---------- production refuses placeholder secrets (T) ----------

PLACEHOLDERS = {  # the values .env.example ships with
    "INTERNAL_API_TOKEN": "change-me-to-a-long-random-string",
    "POSTGRES_PASSWORD": "change-me-postgres",
    "AUTH_DB_PASSWORD": "change-me-auth-db",
    "INGESTION_DB_PASSWORD": "change-me-ingestion-db",
}


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """ENVIRONMENT=production with real-looking secrets everywhere; each test puts one placeholder back."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "x7Qm2-real-random-internal-token-vL9w")
    for name in DB_PASSWORD_ENV_VARS:
        monkeypatch.setenv(name, f"real-{name.lower()}-Zt81")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://auth_user:real-pw-Zt81@postgres:5432/auth_db")
    monkeypatch.setenv("JWT_PRIVATE_KEY_PATH", str(tmp_path / "jwt.pem"))
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    _clear_caches()

    # Startup steps after the check retry for a while (Qdrant 60 s, the gateway's JWKS 20 s): if the check
    # ever lets a placeholder through, fail at once instead.
    def _past_the_check(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("startup went past the secret check")

    async def _past_the_check_async() -> None:
        _past_the_check()

    monkeypatch.setattr(vectorstore, "wait_for_qdrant", _past_the_check)
    monkeypatch.setattr(gateway_main, "_warm_jwks", _past_the_check_async)


def _start(service: str) -> None:
    """Run the service's startup (its lifespan); with a refused secret it fails before connecting anywhere."""
    with TestClient(APPS[service]()):
        pass


@pytest.mark.parametrize("variable", list(PLACEHOLDERS))
@pytest.mark.parametrize("service", list(APPS))
def test_production_refuses_placeholder_secrets(
    service: str, variable: str, production: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(variable, PLACEHOLDERS[variable])
    _clear_caches()
    with pytest.raises(RuntimeError, match=f"placeholder secrets: {variable}$") as refused:
        _start(service)
    assert PLACEHOLDERS[variable] not in str(refused.value)  # names the variable, never its value


@pytest.mark.parametrize("service", ["auth", "ingestion"])
def test_production_refuses_a_placeholder_password_in_database_url(
    service: str, production: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    password = PLACEHOLDERS[f"{service.upper()}_DB_PASSWORD"]
    url = f"postgresql+asyncpg://{service}_user:{password}@postgres:5432/{service}_db"
    monkeypatch.setenv("DATABASE_URL", url)
    _clear_caches()
    with pytest.raises(RuntimeError, match="placeholder secrets: DATABASE_URL$") as refused:
        _start(service)
    assert password not in str(refused.value)


@pytest.mark.parametrize("service", list(APPS))
def test_production_accepts_real_secrets(service: str, production: None) -> None:
    check_production_secrets(SETTINGS[service]())  # what each lifespan runs first


@pytest.mark.parametrize("service", list(APPS))
def test_development_allows_the_placeholders(service: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in PLACEHOLDERS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://auth_user:change-me-auth-db@postgres/auth_db")
    _clear_caches()
    check_production_secrets(SETTINGS[service]())  # ENVIRONMENT=development (test_env)


# ---------- CSP: no API docs in production ----------


def test_gateway_serves_no_api_docs_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STATIC_DIR", str(ROOT / "frontend"))  # the real UI, mounted at /
    dev = TestClient(gateway_main.create_app())
    assert dev.get("/docs").status_code == 200 and dev.get("/openapi.json").status_code == 200

    monkeypatch.setenv("ENVIRONMENT", "production")
    prod = TestClient(gateway_main.create_app())
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        resp = prod.get(path)
        assert resp.status_code == 404, path
        assert "jsdelivr" not in resp.headers["Content-Security-Policy"]
    ui = prod.get("/")
    assert ui.status_code == 200 and '<script type="module" src="js/app.js">' in ui.text


# ---------- only the gateway port is public ----------


def test_only_the_gateway_port_is_published_publicly() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services: dict[str, dict[str, Any]] = compose["services"]
    assert set(services) == {"postgres", "redis", "qdrant", "auth", "ingestion", "retrieval", "gateway"}
    assert services["gateway"]["ports"] == ["8000:8000"]
    for name, service in services.items():
        assert "network_mode" not in service and "expose" not in service, name
        if name != "gateway":
            for port in service.get("ports", []):
                assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} beyond this PC"


# ---------- request-body limits ----------


class Ingestion:
    """Mock ingestion that accepts every upload and records it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(202, json={"jobs": []})


@pytest.fixture
def ingestion() -> Ingestion:
    return Ingestion()


@pytest.fixture
def small_uploads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """MAX_UPLOAD_MB=1, so an upload request may be 4 MB + 1 MB of form overhead."""
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    monkeypatch.setenv("INGESTION_URL", "http://ingestion")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    gateway_config.get_settings.cache_clear()


@pytest.fixture
def gateway(
    small_uploads: None,
    monkeypatch: pytest.MonkeyPatch,
    ingestion: Ingestion,
    fake_redis: Any,
    use_local_verifier: Any,
) -> Iterator[TestClient]:
    transport = httpx.MockTransport(ingestion.handler)
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=transport))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    with TestClient(gateway_main.create_app()) as client:
        yield client


BOUNDARY = "docmind-test-boundary"
MULTIPART = f"multipart/form-data; boundary={BOUNDARY}"


def _multipart_chunks(total_mb: int = 8) -> Iterator[bytes]:
    """An 8 MB one-file upload in 1 MB chunks (finite: a missing limit fails the test, never hangs it)."""
    head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; filename="big.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
    ).encode()
    return itertools.chain(
        [head + b"a" * (MB - len(head))],
        itertools.repeat(b"a" * MB, total_mb - 1),
        [f"\r\n--{BOUNDARY}--\r\n".encode()],
    )


def _post_raw(app: FastAPI, path: str, headers: dict[str, str], chunks: Iterator[bytes]) -> dict[str, Any]:
    """POST straight to the ASGI app, one chunk per receive(); report the response and how much was read."""

    async def run() -> dict[str, Any]:
        read = 0
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            nonlocal read
            chunk = next(chunks, None)
            if chunk is None:
                return {"type": "http.request", "body": b"", "more_body": False}
            read += 1
            return {"type": "http.request", "body": chunk, "more_body": True}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("203.0.113.7", 50000),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return {
            "status": start["status"],
            "headers": {k.decode(): v.decode() for k, v in start["headers"]},
            "json": json.loads(body),
            "chunks_read": read,
        }

    return asyncio.run(run())


UPLOAD_TOO_LARGE = {
    "detail": "upload is larger than 4 MB in total (files may be up to 1 MB each); send fewer files at a time"
}


def test_declared_oversized_upload_is_refused_without_reading_the_body(small_uploads: None) -> None:
    app = gateway_main.create_app()  # no lifespan needed: nothing gets past the limit
    headers = {"Content-Type": MULTIPART, "Content-Length": str(200 * MB)}
    result = _post_raw(app, "/api/documents", headers, _multipart_chunks())
    # 413 before anything is read, before the token is even checked (there is none: otherwise a 401)
    assert result["status"] == 413 and result["json"] == UPLOAD_TOO_LARGE
    assert result["chunks_read"] == 0
    assert result["headers"]["x-content-type-options"] == "nosniff" and "x-request-id" in result["headers"]


def test_chunked_upload_is_cut_off_once_it_passes_the_limit(small_uploads: None) -> None:
    app = gateway_main.create_app()
    result = _post_raw(app, "/api/documents", {"Content-Type": MULTIPART}, _multipart_chunks())
    assert result["status"] == 413 and result["json"] == UPLOAD_TOO_LARGE
    assert result["chunks_read"] == 6  # stopped at the 6th MB of 8: just past 4 MB + 1 MB


def test_uploads_within_the_limit_still_work(
    gateway: TestClient, ingestion: Ingestion, make_token: Callable[..., str]
) -> None:
    admin = _bearer(make_token(role="admin"))
    four = [("files", (f"part-{i}.txt", b"a" * MB, "text/plain")) for i in range(4)]  # 4 files at the limit
    assert gateway.post("/api/documents", files=four, headers=admin).status_code == 202
    assert len(ingestion.requests) == 1

    five = [*four, ("files", ("part-4.txt", b"a" * MB, "text/plain"))]
    resp = gateway.post("/api/documents", files=five, headers=admin)
    assert resp.status_code == 413 and resp.json() == UPLOAD_TOO_LARGE
    assert len(ingestion.requests) == 1  # nothing forwarded


def test_json_bodies_over_1_mb_are_413(gateway: TestClient, fake_redis: Any) -> None:
    huge = {"email": ADMIN_EMAIL, "password": "a" * (2 * MB)}
    declared = gateway.post("/api/auth/login", json=huge)
    assert declared.status_code == 413 and declared.json() == {"detail": "request body is too large"}

    # without a Content-Length (chunked), the body is counted as it arrives
    payload = json.dumps(huge).encode()
    chunks = iter([payload[i : i + 64 * 1024] for i in range(0, len(payload), 64 * 1024)])
    chunked = gateway.post("/api/chat", content=chunks, headers={"Content-Type": "application/json"})
    assert chunked.status_code == 413 and chunked.json() == {"detail": "request body is too large"}

    # refused before the route: the login attempt was not even counted by the rate limiter
    assert asyncio.run(fake_redis.keys("rl:*")) == []
