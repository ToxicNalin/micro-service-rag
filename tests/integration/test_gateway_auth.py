"""Step 5.2: gateway auth routes, the refresh cookie, the login rate limit and user management.

The gateway runs in a TestClient; the real auth app (SQLite) sits behind it through httpx.ASGITransport.
"""

import asyncio
from collections.abc import Iterator
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import Response
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from auth_service import config as auth_config
from auth_service import db as auth_db
from auth_service import keys
from auth_service import main as auth_main
from auth_service.models import Base
from common.security import JWTVerifier, set_verifier
from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service import ratelimit
from gateway_service.clients import ServiceClients
from gateway_service.routers.auth import REFRESH_COOKIE, clear_refresh_cookie, set_refresh_cookie
from tests.conftest import TEST_AUDIENCE, TEST_ISSUER

PASSWORD = "river-stone-2048"
NEW_PASSWORD = "mountain-lake-4096"
ADMIN = {
    "tenant_name": "Acme Inc",
    "full_name": "Ada Admin",
    "email": "ada@acme.example",
    "password": PASSWORD,
}
TOKEN_KEYS = {"access_token", "token_type", "expires_in"}
WEEK_S = 7 * 24 * 3600


class AuthUpstream(httpx.AsyncBaseTransport):
    """Sends http://auth/* to the real auth app in-process, records every request, and can play dead."""

    def __init__(self, app: Any) -> None:
        self.asgi = httpx.ASGITransport(app=app)
        self.requests: list[httpx.Request] = []
        self.down = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down or request.url.host != "auth":
            raise httpx.ConnectError("connection refused", request=request)
        return await self.asgi.handle_async_request(request)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


class Clock:
    """A settable clock for the rate limiter, pinned 10 s into a 60 s window."""

    def __init__(self) -> None:
        self.now = 1_800_000_010.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fixed = Clock()
    monkeypatch.setattr(ratelimit, "_now", fixed)
    return fixed


@pytest.fixture
def auth_upstream(monkeypatch: pytest.MonkeyPatch, sqlite_url: str, tmp_path: Path) -> Iterator[AuthUpstream]:
    """The real auth app on a fresh SQLite database. ASGITransport runs no lifespan: do its startup here."""
    monkeypatch.setenv("DATABASE_URL", sqlite_url)
    monkeypatch.setenv("JWT_PRIVATE_KEY_PATH", str(tmp_path / "jwt.pem"))
    auth_config.get_settings.cache_clear()
    auth_db.reset_engine()
    engine = sa.create_engine(sqlite_url.replace("sqlite+aiosqlite://", "sqlite://", 1))
    Base.metadata.create_all(engine)
    engine.dispose()
    keys.init_keys(str(tmp_path / "jwt.pem"))
    # one process: the gateway and auth both verify with auth's public key
    set_verifier(JWTVerifier(issuer=TEST_ISSUER, audience=TEST_AUDIENCE, public_key=keys.public_key()))
    yield AuthUpstream(auth_main.create_app())
    auth_db.reset_engine()
    auth_config.get_settings.cache_clear()


@pytest.fixture
def gateway(
    monkeypatch: pytest.MonkeyPatch, auth_upstream: AuthUpstream, fake_redis: Any, tmp_path: Path
) -> Iterator[TestClient]:
    monkeypatch.setenv("AUTH_URL", "http://auth")
    monkeypatch.setenv("INGESTION_URL", "http://ingestion")
    monkeypatch.setenv("RETRIEVAL_URL", "http://retrieval")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    gateway_config.get_settings.cache_clear()
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=auth_upstream))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    with TestClient(gateway_main.create_app()) as client:
        yield client
    gateway_config.get_settings.cache_clear()


# ---------- helpers ----------


def _register(client: TestClient, **overrides: str) -> httpx.Response:
    resp = client.post("/api/auth/register", json={**ADMIN, **overrides})
    assert resp.status_code == 201, resp.text
    return resp


def _login(client: TestClient, email: str, password: str = PASSWORD) -> httpx.Response:
    return client.post("/api/auth/login", json={"email": email, "password": password})


def _bearer(resp: httpx.Response) -> dict[str, str]:
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _cookie(resp: httpx.Response) -> Any:
    """The parsed docmind_refresh Set-Cookie of a response (a Morsel)."""
    headers = resp.headers.get_list("set-cookie")
    assert len(headers) == 1, headers
    jar: SimpleCookie = SimpleCookie()
    jar.load(headers[0])
    return jar[REFRESH_COOKIE]


def _send_refresh_cookie(client: TestClient, value: str) -> httpx.Response:
    """POST /api/auth/refresh with exactly this cookie (as a browser that kept an old one would)."""
    client.cookies.clear()
    return client.post("/api/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={value}"})


def _run(awaitable: Any) -> Any:
    """Run one fakeredis call from a sync test (fakeredis keeps its data across event loops)."""
    return asyncio.run(awaitable)


def _assert_cleared(resp: httpx.Response) -> None:
    morsel = _cookie(resp)
    assert morsel.value == "" and morsel["max-age"] == "0" and morsel["path"] == "/api/auth"


# ---------- register / login ----------


def test_register_sets_httponly_cookie_and_hides_refresh_token(
    gateway: TestClient, auth_upstream: AuthUpstream
) -> None:
    resp = _register(gateway)
    body = resp.json()
    assert set(body) == TOKEN_KEYS and body["token_type"] == "bearer" and body["expires_in"] == 900
    assert "refresh" not in resp.text  # neither refresh_token nor refresh_expires_in reaches the browser
    assert resp.headers["Cache-Control"] == "no-store"

    morsel = _cookie(resp)
    assert morsel.value and morsel.value not in resp.text
    assert morsel["httponly"] is True
    assert morsel["samesite"].lower() == "strict"
    assert morsel["path"] == "/api/auth"
    assert morsel["max-age"] == str(WEEK_S)
    assert not morsel["secure"]  # COOKIE_SECURE defaults to false (plain http on localhost)

    me = gateway.get("/api/auth/me", headers=_bearer(resp))
    assert me.status_code == 200
    assert me.json()["user"]["role"] == "admin" and me.json()["tenant"]["name"] == "Acme Inc"

    # auth sees the browser's IP and User-Agent, and the request ID
    (upstream,) = [r for r in auth_upstream.requests if r.url.path == "/auth/register"]
    assert upstream.headers["X-Forwarded-For"] == "testclient"
    assert upstream.headers["User-Agent"] == "testclient"
    assert upstream.headers["X-Request-ID"] == resp.headers["X-Request-ID"]


def test_register_rejects_extra_fields_without_calling_auth(
    gateway: TestClient, auth_upstream: AuthUpstream
) -> None:
    resp = gateway.post("/api/auth/register", json={**ADMIN, "tenant_id": "someone-else"})
    assert resp.status_code == 422
    assert auth_upstream.requests == []


def test_register_conflict_is_relayed_without_a_cookie(gateway: TestClient) -> None:
    _register(gateway)
    gateway.cookies.clear()
    resp = gateway.post("/api/auth/register", json={**ADMIN, "tenant_name": "Other Org"})
    assert resp.status_code == 409
    assert "set-cookie" not in resp.headers


def test_login_returns_access_token_and_cookie(gateway: TestClient) -> None:
    _register(gateway)
    gateway.cookies.clear()
    resp = _login(gateway, ADMIN["email"])
    assert resp.status_code == 200 and set(resp.json()) == TOKEN_KEYS
    assert _cookie(resp).value and _cookie(resp)["httponly"] is True

    wrong = _login(gateway, ADMIN["email"], "wrong-password-1")
    assert wrong.status_code == 401 and wrong.json() == {"detail": "invalid email or password"}
    assert "set-cookie" not in wrong.headers


def test_cookie_secure_follows_settings(gateway: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COOKIE_SECURE", "true")
    gateway_config.get_settings.cache_clear()
    assert _cookie(_register(gateway))["secure"] is True

    response = Response()
    set_refresh_cookie(response, "tok", 60, True)
    clear_refresh_cookie(response)
    first, second = response.headers.getlist("set-cookie")
    assert "Secure" in first and "Max-Age=60" in first
    assert "Secure" in second and "Max-Age=0" in second and "Path=/api/auth" in second


# ---------- refresh ----------


def test_refresh_rotates_cookie_and_returns_new_access_token(gateway: TestClient) -> None:
    registered = _register(gateway)
    first_cookie = _cookie(registered).value

    resp = gateway.post("/api/auth/refresh")  # the client sends the cookie, like a browser
    assert resp.status_code == 200 and set(resp.json()) == TOKEN_KEYS
    assert resp.headers["Cache-Control"] == "no-store"
    rotated = _cookie(resp)
    assert rotated.value and rotated.value != first_cookie
    assert rotated["httponly"] is True and rotated["path"] == "/api/auth"
    assert resp.json()["access_token"] != registered.json()["access_token"]
    assert gateway.get("/api/auth/me", headers=_bearer(resp)).status_code == 200

    # the rotated cookie works again
    again = gateway.post("/api/auth/refresh")
    assert again.status_code == 200
    latest = _cookie(again).value

    # replaying the first (revoked) cookie: reuse detected, the cookie is cleared...
    replay = _send_refresh_cookie(gateway, first_cookie)
    assert replay.status_code == 401 and replay.json() == {"detail": "refresh token reuse detected"}
    _assert_cleared(replay)
    # ...and auth revoked the whole family, including the newest token
    assert _send_refresh_cookie(gateway, latest).status_code == 401


def test_refresh_without_cookie_is_401(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    resp = gateway.post("/api/auth/refresh")
    assert resp.status_code == 401 and resp.json() == {"detail": "missing refresh token"}
    assert auth_upstream.requests == []


@pytest.mark.parametrize("value", ["not-a-real-token", "x" * 600])
def test_refresh_with_bad_cookie_is_401_and_clears_it(gateway: TestClient, value: str) -> None:
    resp = _send_refresh_cookie(gateway, value)
    assert resp.status_code == 401 and resp.json() == {"detail": "invalid refresh token"}
    assert value not in resp.text  # auth's 422 for an over-long value would echo it: never relayed
    _assert_cleared(resp)


# ---------- logout ----------


def test_logout_revokes_token_and_clears_cookie(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    token = _cookie(_register(gateway)).value
    resp = gateway.post("/api/auth/logout")
    assert resp.status_code == 204 and resp.content == b""
    _assert_cleared(resp)
    assert REFRESH_COOKIE not in gateway.cookies

    (call,) = [r for r in auth_upstream.requests if r.url.path == "/auth/logout"]
    assert call.content == httpx.Request("POST", "/", json={"refresh_token": token}).content
    assert gateway.post("/api/auth/refresh").status_code == 401  # no cookie any more
    assert _send_refresh_cookie(gateway, token).status_code == 401  # and the token itself is revoked


def test_logout_without_cookie_is_204(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    resp = gateway.post("/api/auth/logout")
    assert resp.status_code == 204
    _assert_cleared(resp)
    assert auth_upstream.requests == []


def test_logout_clears_cookie_even_when_auth_is_down(
    gateway: TestClient, auth_upstream: AuthUpstream
) -> None:
    _register(gateway)
    auth_upstream.down = True
    resp = gateway.post("/api/auth/logout")
    assert resp.status_code == 204
    _assert_cleared(resp)


# ---------- me / change password ----------


def test_me_needs_a_valid_bearer_token(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    assert gateway.get("/api/auth/me").status_code == 401
    assert gateway.get("/api/auth/me", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert auth_upstream.requests == []  # rejected at the gateway


def test_change_password_clears_cookie(gateway: TestClient) -> None:
    registered = _register(gateway)
    old_cookie = _cookie(registered).value

    wrong = gateway.post(
        "/api/auth/change-password",
        json={"current_password": "not-my-password-1", "new_password": NEW_PASSWORD},
        headers=_bearer(registered),
    )
    assert wrong.status_code == 400 and "set-cookie" not in wrong.headers

    resp = gateway.post(
        "/api/auth/change-password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=_bearer(registered),
    )
    assert resp.status_code == 204
    _assert_cleared(resp)
    assert _send_refresh_cookie(gateway, old_cookie).status_code == 401  # auth revoked every session
    assert _login(gateway, ADMIN["email"], NEW_PASSWORD).status_code == 200


# ---------- rate limiting ----------


def test_eleventh_login_attempt_from_one_ip_gets_429(
    gateway: TestClient, auth_upstream: AuthUpstream, clock: Clock, fake_redis: Any
) -> None:
    for _ in range(10):
        assert _login(gateway, "nobody@acme.example", "wrong-password-1").status_code == 401
    blocked = _login(gateway, "nobody@acme.example", "wrong-password-1")
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "too many attempts, try again later"}
    assert blocked.headers["Retry-After"] == "50"  # the clock is 10 s into the window
    assert auth_upstream.paths().count("/auth/login") == 10  # the 11th never reached auth
    # register shares the per-IP budget
    assert gateway.post("/api/auth/register", json=ADMIN).status_code == 429

    window = int(clock.now // 60)
    key = f"rl:login:testclient:{window}"
    assert int(_run(fake_redis.get(key))) == 12
    assert 0 < _run(fake_redis.ttl(key)) <= 60

    clock.now += 60  # next window
    assert _login(gateway, "nobody@acme.example", "wrong-password-1").status_code == 401


def test_rate_limiter_fails_closed_when_redis_is_down(
    gateway: TestClient, auth_upstream: AuthUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_pipeline(*args: Any, **kwargs: Any) -> None:
        raise RedisConnectionError("redis is down")

    monkeypatch.setattr(gateway.app.state.redis, "pipeline", broken_pipeline)
    resp = _login(gateway, ADMIN["email"])
    assert resp.status_code == 503 and resp.json() == {"detail": "redis unavailable"}
    assert auth_upstream.requests == []


async def test_hit_counts_per_prefix_and_window(fake_redis: Any, clock: Clock) -> None:
    results = [await ratelimit.hit(fake_redis, "rl:test:a", 3) for _ in range(4)]
    assert [allowed for allowed, _ in results] == [True, True, True, False]
    assert {retry for _, retry in results} == {50}
    assert (await ratelimit.hit(fake_redis, "rl:test:b", 3))[0] is True  # another key has its own budget
    clock.now += 50  # the very start of the next window
    assert await ratelimit.hit(fake_redis, "rl:test:a", 3) == (True, 60)


def test_auth_down_is_503(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    auth_upstream.down = True
    resp = _login(gateway, ADMIN["email"])
    assert resp.status_code == 503 and resp.json() == {"detail": "auth unavailable"}


# ---------- user management ----------


def test_user_management_is_admin_only(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    admin = _bearer(_register(gateway))
    created = gateway.post(
        "/api/users",
        json={"email": "bob@acme.example", "full_name": "Bob Member", "password": PASSWORD},
        headers=admin,
    )
    assert created.status_code == 201 and created.json()["role"] == "member"
    bob_id = created.json()["id"]

    listed = gateway.get("/api/users", headers=admin)
    assert listed.status_code == 200
    assert {u["email"] for u in listed.json()} == {"ada@acme.example", "bob@acme.example"}

    member = _bearer(_login(gateway, "bob@acme.example"))
    calls_before = len(auth_upstream.requests)
    forbidden = [
        gateway.get("/api/users", headers=member),
        gateway.post(
            "/api/users",
            json={"email": "eve@acme.example", "full_name": "Eve", "password": PASSWORD},
            headers=member,
        ),
        gateway.patch(f"/api/users/{bob_id}", json={"role": "admin"}, headers=member),
        gateway.delete(f"/api/users/{bob_id}", headers=member),
    ]
    assert [r.status_code for r in forbidden] == [403, 403, 403, 403]
    assert forbidden[0].json() == {"detail": "insufficient role"}
    assert len(auth_upstream.requests) == calls_before  # stopped at the gateway

    renamed = gateway.patch(f"/api/users/{bob_id}", json={"full_name": "Robert"}, headers=admin)
    assert renamed.status_code == 200
    assert renamed.json()["full_name"] == "Robert" and renamed.json()["role"] == "member"
    patch_call = auth_upstream.requests[-1]
    assert patch_call.url.path == f"/users/{bob_id}" and patch_call.content == b'{"full_name":"Robert"}'

    deactivated = gateway.delete(f"/api/users/{bob_id}", headers=admin)
    assert deactivated.status_code == 204 and deactivated.content == b""
    assert _login(gateway, "bob@acme.example").status_code == 403  # account disabled


def test_user_routes_validate_at_the_gateway(gateway: TestClient, auth_upstream: AuthUpstream) -> None:
    admin = _bearer(_register(gateway))
    calls_before = len(auth_upstream.requests)
    bad_id = gateway.patch("/api/users/not-a-uuid", json={"full_name": "X"}, headers=admin)
    assert bad_id.status_code == 422
    smuggled = gateway.post(
        "/api/users",
        json={"email": "x@acme.example", "full_name": "X", "password": PASSWORD, "tenant_id": "t2"},
        headers=admin,
    )
    assert smuggled.status_code == 422
    bad_role = gateway.patch(
        "/api/users/00000000-0000-0000-0000-000000000001", json={"role": "owner"}, headers=admin
    )
    assert bad_role.status_code == 422
    assert len(auth_upstream.requests) == calls_before


def test_another_tenants_user_is_404(gateway: TestClient) -> None:
    acme = _bearer(_register(gateway))
    bob_id = gateway.post(
        "/api/users",
        json={"email": "bob@acme.example", "full_name": "Bob", "password": PASSWORD},
        headers=acme,
    ).json()["id"]
    globex = _bearer(_register(gateway, tenant_name="Globex", email="gus@globex.example"))
    assert (
        gateway.patch(f"/api/users/{bob_id}", json={"full_name": "Hacked"}, headers=globex).status_code == 404
    )
    assert gateway.delete(f"/api/users/{bob_id}", headers=globex).status_code == 404
    assert "bob@acme.example" not in gateway.get("/api/users", headers=globex).text
