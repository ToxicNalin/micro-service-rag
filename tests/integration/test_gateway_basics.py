"""Step 5.1: gateway skeleton - security headers, request-ID forwarding, health, upstream errors, relay."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount

from common.security import Principal
from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service.clients import ServiceClients, UpstreamError, relay
from gateway_service.middleware import CONTENT_SECURITY_POLICY, SECURITY_HEADERS

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


class Upstreams:
    """A MockTransport standing in for auth, ingestion and retrieval; records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status: dict[str, int] = {"auth": 200, "ingestion": 200, "retrieval": 200}
        self.unreachable: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        service = request.url.host
        if service in self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        code = self.status.get(service, 404)
        return httpx.Response(
            code, json={"status": "ok" if code == 200 else "down", "path": request.url.path}
        )


@pytest.fixture
def upstreams() -> Upstreams:
    return Upstreams()


@pytest.fixture
def gateway(
    monkeypatch: pytest.MonkeyPatch, upstreams: Upstreams, fake_redis: Any, use_local_verifier: Any
) -> Iterator[TestClient]:
    """The gateway app with mocked internal services, fakeredis and the static placeholder UI."""
    monkeypatch.setenv("AUTH_URL", "http://auth")
    monkeypatch.setenv("INGESTION_URL", "http://ingestion")
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval")
    monkeypatch.setenv("STATIC_DIR", str(FRONTEND))
    gateway_config.get_settings.cache_clear()
    transport = httpx.MockTransport(upstreams.handler)
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=transport))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    app = gateway_main.create_app()

    @app.get("/test/upstream-error")
    async def boom_upstream() -> None:
        raise UpstreamError("retrieval")

    @app.get("/test/crash")
    async def boom() -> None:
        raise RuntimeError("secret internals")

    # the static mount at "/" catches every path, so keep it last (as create_app does for real routes)
    mounts = [r for r in app.router.routes if isinstance(r, Mount)]
    for mount in mounts:
        app.router.routes.remove(mount)
    app.router.routes.extend(mounts)

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    gateway_config.get_settings.cache_clear()


def _assert_security_headers(resp: httpx.Response, csp: str = CONTENT_SECURITY_POLICY) -> None:
    for name, value in SECURITY_HEADERS.items():
        expected = csp if name == "Content-Security-Policy" else value
        assert resp.headers.get(name) == expected, f"{name} missing or wrong on {resp.request.url.path}"


# ---------- security headers ----------


@pytest.mark.parametrize(
    "path", ["/health", "/", "/index.html", "/no/such/page", "/test/upstream-error", "/test/crash"]
)
def test_security_headers_on_every_response(gateway: TestClient, path: str) -> None:
    resp = gateway.get(path)
    _assert_security_headers(resp)
    assert resp.headers["X-Request-ID"]


def test_csp_is_strict_for_the_app(gateway: TestClient) -> None:
    csp = gateway.get("/").headers["Content-Security-Policy"]
    assert "script-src 'self';" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert "frame-ancestors 'none'" in csp


def test_docs_pages_get_their_own_csp(gateway: TestClient) -> None:
    resp = gateway.get("/docs")
    assert resp.status_code == 200
    csp = resp.headers["Content-Security-Policy"]
    assert "https://cdn.jsdelivr.net" in csp and "frame-ancestors 'none'" in csp
    assert resp.headers["X-Frame-Options"] == "DENY"
    # the relaxed policy must not leak to other paths that merely start with "docs"
    assert "jsdelivr" not in gateway.get("/docs-not-really").headers["Content-Security-Policy"]


# ---------- static UI ----------


def test_serves_the_ui(gateway: TestClient) -> None:
    resp = gateway.get("/")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/html")
    assert 'id="auth-view"' in resp.text and 'id="app-view"' in resp.text
    assert '<script type="module" src="js/app.js"></script>' in resp.text


JAVASCRIPT_TYPES = ("text/javascript", "application/javascript")


@pytest.mark.parametrize(
    ("path", "allowed_types"),
    [
        ("/js/app.js", JAVASCRIPT_TYPES),
        ("/js/ui.js", JAVASCRIPT_TYPES),
        ("/js/api.js", JAVASCRIPT_TYPES),
        ("/vendor/marked.esm.js", JAVASCRIPT_TYPES),
        ("/vendor/purify.es.js", JAVASCRIPT_TYPES),
        ("/css/styles.css", ("text/css",)),
    ],
)
def test_ui_files_have_the_types_browsers_require(
    gateway: TestClient, path: str, allowed_types: tuple[str, ...]
) -> None:
    # with X-Content-Type-Options: nosniff, a module script served as anything but JavaScript is refused
    resp = gateway.get(path)
    assert resp.status_code == 200
    assert resp.headers["content-type"].split(";")[0] in allowed_types
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_api_routes_win_over_static_files(gateway: TestClient) -> None:
    assert gateway.get("/health").headers["content-type"].startswith("application/json")


# ---------- health ----------


def test_health_all_ok(gateway: TestClient, upstreams: Upstreams) -> None:
    resp = gateway.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"gateway": "ok", "auth": "ok", "ingestion": "ok", "retrieval": "ok", "redis": "ok"}
    assert {r.url.host for r in upstreams.requests} == {"auth", "ingestion", "retrieval"}
    assert {r.url.path for r in upstreams.requests} == {"/health"}


def test_health_reports_upstream_returning_500_as_down(gateway: TestClient, upstreams: Upstreams) -> None:
    upstreams.status["retrieval"] = 500
    resp = gateway.get("/health")
    assert resp.status_code == 503
    body = resp.json()
    assert (
        body["retrieval"] == "down"
        and body["auth"] == "ok"
        and body["ingestion"] == "ok"
        and body["redis"] == "ok"
    )


def test_health_reports_unreachable_upstream_as_down(gateway: TestClient, upstreams: Upstreams) -> None:
    upstreams.unreachable.add("auth")
    resp = gateway.get("/health")
    assert resp.status_code == 503 and resp.json()["auth"] == "down"


def test_health_reports_redis_down(gateway: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken_ping() -> bool:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(gateway.app.state.redis, "ping", broken_ping)
    resp = gateway.get("/health")
    assert resp.status_code == 503 and resp.json()["redis"] == "down"


# ---------- request IDs and upstream errors ----------


def test_request_id_is_forwarded_to_upstream_calls(gateway: TestClient, upstreams: Upstreams) -> None:
    resp = gateway.get("/health", headers={"X-Request-ID": "trace-me-123"})
    assert resp.headers["X-Request-ID"] == "trace-me-123"
    assert len(upstreams.requests) == 3
    assert all(r.headers["X-Request-ID"] == "trace-me-123" for r in upstreams.requests)


def test_upstream_error_becomes_503(gateway: TestClient) -> None:
    resp = gateway.get("/test/upstream-error")
    assert resp.status_code == 503 and resp.json() == {"detail": "retrieval unavailable"}


def test_unhandled_error_is_generic(gateway: TestClient) -> None:
    resp = gateway.get("/test/crash", headers={"X-Request-ID": "req-gw-1"})
    assert resp.status_code == 500
    assert resp.json() == {"detail": "internal error", "request_id": "req-gw-1"}
    assert "secret internals" not in resp.text


# ---------- ServiceClients ----------


@pytest.fixture
def clients_and_log(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Callable[..., ServiceClients], list[httpx.Request]]:
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval:8002/")
    gateway_config.get_settings.cache_clear()
    seen: list[httpx.Request] = []

    def make(handler: Callable[[httpx.Request], httpx.Response]) -> ServiceClients:
        def record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        return ServiceClients(gateway_config.get_settings(), transport=httpx.MockTransport(record))

    return make, seen


async def test_request_forwards_user_token_and_client_ip(
    clients_and_log: tuple, principal_factory: Callable[..., Principal]
) -> None:
    make, seen = clients_and_log
    clients = make(lambda r: httpx.Response(200, json={}))
    p = principal_factory()
    await clients.request("retrieval", "GET", "/x", principal=p, client_ip="203.0.113.7")
    (req,) = seen
    assert str(req.url) == "http://retrieval:8002/x"
    assert req.headers["Authorization"] == f"Bearer {p.token}"
    assert req.headers["X-Forwarded-For"] == "203.0.113.7"
    assert "X-Request-ID" in req.headers
    with pytest.raises(ValueError):
        await clients.request("payments", "GET", "/")
    await clients.aclose()


async def test_transport_error_becomes_upstream_error(clients_and_log: tuple) -> None:
    make, _ = clients_and_log

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    clients = make(refuse)
    with pytest.raises(UpstreamError) as info:
        await clients.request("retrieval", "GET", "/health")
    assert info.value.service == "retrieval"
    await clients.aclose()


async def test_search_raises_on_non_2xx(
    clients_and_log: tuple, principal_factory: Callable[..., Principal]
) -> None:
    make, seen = clients_and_log
    clients = make(lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(UpstreamError):
        await clients.search(principal_factory(), {"query": "q"})
    ok = make(lambda r: httpx.Response(200, json={"results": [], "queries": ["q"], "timings": {}}))
    assert (await ok.search(principal_factory(), {"query": "q"}))["queries"] == ["q"]
    assert json.loads(seen[-1].content) == {"query": "q"} and seen[-1].url.path == "/search"


@pytest.mark.parametrize("failure", ["http_500", "connect_error", "bad_json"])
async def test_cache_calls_never_raise(
    clients_and_log: tuple, principal_factory: Callable[..., Principal], failure: str
) -> None:
    make, _ = clients_and_log

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "connect_error":
            raise httpx.ConnectError("refused", request=request)
        if failure == "bad_json":
            return httpx.Response(200, text="not json")
        return httpx.Response(500, text="boom")

    clients = make(handler)
    assert await clients.cache_lookup(principal_factory(), "q", None) is None
    await clients.cache_store(principal_factory(), {"question": "q"})  # must not raise


def test_relay() -> None:
    assert relay(httpx.Response(204)).status_code == 204
    json_resp = relay(httpx.Response(404, json={"detail": "document not found"}))
    assert json_resp.status_code == 404 and json.loads(json_resp.body) == {"detail": "document not found"}
    text_resp = relay(httpx.Response(502, text="x" * 900, headers={"content-type": "text/plain"}))
    assert text_resp.status_code == 502 and json.loads(text_resp.body) == {"detail": "x" * 500}
