"""Step 5.5: chat memory in Redis, the per-user rate limit and the sessions API (fakeredis, no network)."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from common.security import Principal
from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service import memory as memory_module
from gateway_service import ratelimit
from gateway_service.clients import ServiceClients, UpstreamError
from gateway_service.memory import ChatMemory
from gateway_service.ratelimit import user_rate_limit

WEEK_S = 7 * 24 * 3600
SOURCES = [
    {
        "n": 1,
        "doc_id": "d1",
        "source": "manual.pdf",
        "page": 4,
        "heading": "Warranty",
        "snippet": "Two years...",
        "relevance": 0.93,
        "context": "The X200 has a two-year warranty. " * 20,
    }
]


class Clock:
    def __init__(self, now: float = 1_800_000_010.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fixed = Clock()
    monkeypatch.setattr(memory_module, "_now", fixed)
    monkeypatch.setattr(ratelimit, "_now", fixed)
    return fixed


@pytest.fixture
def mem(fake_redis: Any, clock: Clock) -> ChatMemory:
    return ChatMemory(fake_redis, max_messages=4)


@pytest.fixture
def alice(principal_factory: Callable[..., Principal]) -> Principal:
    return principal_factory(tenant_id="t1", user_id="u1")


# ---------- keys (I5) ----------


def test_keys_are_tenant_and_user_prefixed(alice: Principal) -> None:
    assert ChatMemory.chat_key(alice, "s1") == "t:t1:chat:u1:s1"
    assert ChatMemory.sessions_key(alice) == "t:t1:sessions:u1"
    assert ChatMemory.meta_key(alice, "s1") == "t:t1:session:u1:s1"


@pytest.mark.parametrize("sid", ["", "a:b", "a b", "x" * 65, "../x", "é", "a*"])
def test_bad_session_ids_are_refused(alice: Principal, sid: str) -> None:
    with pytest.raises(ValueError):
        ChatMemory.chat_key(alice, sid)
    with pytest.raises(ValueError):
        ChatMemory.meta_key(alice, sid)


# ---------- append / load ----------


async def test_append_exchange_stores_both_messages(mem: ChatMemory, alice: Principal, clock: Clock) -> None:
    await mem.append_exchange(
        alice, "s1", "How long is the warranty?", "Two years [1].", SOURCES, cached=False
    )
    messages = await mem.get_messages(alice, "s1")
    assert messages == [
        {"role": "user", "content": "How long is the warranty?", "ts": clock.now},
        {
            "role": "assistant",
            "content": "Two years [1].",
            "ts": clock.now,
            "sources": [{"n": 1, "source": "manual.pdf", "page": 4}],  # only n, source, page are kept
            "cached": False,
        },
    ]
    assert await mem.load(alice, "s1") == messages


async def test_every_key_is_tenant_prefixed_and_expires(
    mem: ChatMemory, alice: Principal, fake_redis: Any
) -> None:
    await mem.append_exchange(alice, "s1", "q", "a", [], cached=True)
    keys = sorted(await fake_redis.keys("*"))
    assert keys == ["t:t1:chat:u1:s1", "t:t1:session:u1:s1", "t:t1:sessions:u1"]
    for key in keys:
        assert 0 < await fake_redis.ttl(key) <= WEEK_S


async def test_list_is_trimmed_and_load_returns_the_last_max_messages(
    fake_redis: Any, alice: Principal, clock: Clock
) -> None:
    mem = ChatMemory(fake_redis, max_messages=2)
    for i in range(5):
        await mem.append_exchange(alice, "s1", f"q{i}", f"a{i}", [], cached=False)
    assert await fake_redis.llen(ChatMemory.chat_key(alice, "s1")) == 8  # 4 × max_messages
    assert [m["content"] for m in await mem.load(alice, "s1")] == ["q4", "a4"]
    assert [m["content"] for m in await mem.get_messages(alice, "s1")][0] == "q1"


async def test_title_and_timestamps(mem: ChatMemory, alice: Principal, clock: Clock, fake_redis: Any) -> None:
    first = "  How long\n is the   warranty on the X200 headphones, and does it cover the battery too?"
    await mem.append_exchange(alice, "s1", first, "a", [], cached=False)
    created = clock.now
    clock.now += 30
    await mem.append_exchange(alice, "s1", "And the X300?", "b", [], cached=False)
    meta = await fake_redis.hgetall(ChatMemory.meta_key(alice, "s1"))
    assert (
        meta["title"] == "How long is the warranty on the X200 headphones, and does it"
    )  # 60, spaces collapsed
    assert float(meta["created_at"]) == created and float(meta["updated_at"]) == clock.now


# ---------- sessions ----------


async def test_list_sessions_newest_first(mem: ChatMemory, alice: Principal, clock: Clock) -> None:
    for sid in ("s1", "s2", "s3"):
        await mem.append_exchange(alice, sid, f"question {sid}", "a", [], cached=False)
        clock.now += 10
    listed = await mem.list_sessions(alice)
    assert [s["session_id"] for s in listed] == ["s3", "s2", "s1"]
    assert listed[0] == {"session_id": "s3", "title": "question s3", "updated_at": 1_800_000_030.0}
    assert [s["session_id"] for s in await mem.list_sessions(alice, limit=2)] == ["s3", "s2"]

    await mem.append_exchange(
        alice, "s1", "back to s1", "a", [], cached=False
    )  # activity moves it to the top
    assert [s["session_id"] for s in await mem.list_sessions(alice)] == ["s1", "s3", "s2"]


async def test_list_sessions_drops_expired_sessions(
    mem: ChatMemory, alice: Principal, fake_redis: Any
) -> None:
    for sid in ("s1", "s2"):
        await mem.append_exchange(alice, sid, "q", "a", [], cached=False)
    await fake_redis.delete(ChatMemory.chat_key(alice, "s2"))  # as if its messages had expired
    assert [s["session_id"] for s in await mem.list_sessions(alice)] == ["s1"]
    assert await fake_redis.zrange(ChatMemory.sessions_key(alice), 0, -1) == ["s1"]


async def test_unknown_session_has_no_messages(mem: ChatMemory, alice: Principal) -> None:
    assert await mem.get_messages(alice, "nope") is None
    assert await mem.load(alice, "nope") == []
    assert await mem.list_sessions(alice) == []


async def test_delete_session(mem: ChatMemory, alice: Principal, fake_redis: Any) -> None:
    await mem.append_exchange(alice, "s1", "q", "a", [], cached=False)
    await mem.delete_session(alice, "s1")
    assert await mem.get_messages(alice, "s1") is None
    assert await fake_redis.keys("*") == []  # chat, meta and the now-empty sorted set are gone
    await mem.delete_session(alice, "s1")  # idempotent


async def test_users_and_tenants_are_isolated(
    mem: ChatMemory, alice: Principal, principal_factory: Callable[..., Principal]
) -> None:
    colleague = principal_factory(tenant_id="t1", user_id="u2")  # same tenant, other user
    namesake = principal_factory(tenant_id="t2", user_id="u1")  # other tenant, same user id
    await mem.append_exchange(alice, "s1", "alice's secret question", "a", [], cached=False)
    for other in (colleague, namesake):
        assert await mem.list_sessions(other) == []
        assert await mem.get_messages(other, "s1") is None
        assert await mem.load(other, "s1") == []
        await mem.delete_session(other, "s1")  # touches only their own keys
    await mem.append_exchange(colleague, "s1", "bob's question", "b", [], cached=False)
    assert [m["content"] for m in await mem.get_messages(alice, "s1")] == ["alice's secret question", "a"]


# ---------- as_llm_messages ----------


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([], []),
        (
            [{"role": "user", "content": "q1", "ts": 1},
             {"role": "assistant", "content": "a1", "sources": []}],
            [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        ),
        (  # leading assistant dropped, trailing user dropped
            [{"role": "assistant", "content": "a0"}, {"role": "user", "content": "q1"},
             {"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"}],
            [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        ),
        (  # consecutive same-role messages merged; empty and unknown ones skipped
            [{"role": "user", "content": "q1"}, {"role": "user", "content": "q1b"},
             {"role": "assistant", "content": ""}, {"role": "system", "content": "x"},
             {"role": "assistant", "content": "a1"}, {"role": "assistant", "content": "a1b"}],
            [{"role": "user", "content": "q1\n\nq1b"}, {"role": "assistant", "content": "a1\n\na1b"}],
        ),
        ([{"role": "user", "content": "only a question"}], []),
    ],
)  # fmt: skip
def test_as_llm_messages(history: list[dict], expected: list[dict]) -> None:
    turns = ChatMemory.as_llm_messages(history)
    assert turns == expected
    assert all(t["role"] == ("user" if i % 2 == 0 else "assistant") for i, t in enumerate(turns))


# ---------- rate limiting ----------


async def test_hit_blocks_request_n_plus_1_and_resets_after_the_window(fake_redis: Any, clock: Clock) -> None:
    assert [(await ratelimit.hit(fake_redis, "rl:user:u1", 3))[0] for _ in range(4)] == [
        True,
        True,
        True,
        False,
    ]
    clock.now += 60
    assert (await ratelimit.hit(fake_redis, "rl:user:u1", 3))[0] is True


@pytest.fixture
def limited_app(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, use_local_verifier: Any, clock: Clock
) -> Iterator[TestClient]:
    """A tiny app with one route behind user_rate_limit (the chat routes arrive in Step 5.6)."""
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "3")
    gateway_config.get_settings.cache_clear()
    app = FastAPI()
    app.state.redis = fake_redis
    app.add_exception_handler(UpstreamError, gateway_main._upstream_error)

    @app.post("/limited")
    async def limited(principal: Principal = Depends(user_rate_limit)) -> dict[str, str]:
        return {"user": principal.user_id}

    with TestClient(app) as client:
        yield client
    gateway_config.get_settings.cache_clear()


def test_user_rate_limit_is_per_user(
    limited_app: TestClient, make_token: Callable[..., str], fake_redis: Any, clock: Clock
) -> None:
    u1 = {"Authorization": f"Bearer {make_token(user_id='u1')}"}
    u2 = {"Authorization": f"Bearer {make_token(user_id='u2')}"}
    assert [limited_app.post("/limited", headers=u1).status_code for _ in range(3)] == [200, 200, 200]
    blocked = limited_app.post("/limited", headers=u1)
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "50"
    assert limited_app.post("/limited", headers=u2).json() == {"user": "u2"}  # someone else is unaffected
    assert limited_app.post("/limited").status_code == 401  # no token: rejected before counting
    assert limited_app.portal.call(fake_redis.get, f"rl:user:u1:{int(clock.now // 60)}") == "4"

    clock.now += 60
    assert limited_app.post("/limited", headers=u1).status_code == 200


def test_user_rate_limit_fails_closed(
    limited_app: TestClient, make_token: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise RedisConnectionError("redis is down")

    monkeypatch.setattr(limited_app.app.state.redis, "pipeline", broken)
    resp = limited_app.post("/limited", headers={"Authorization": f"Bearer {make_token()}"})
    assert resp.status_code == 503 and resp.json() == {"detail": "redis unavailable"}


# ---------- sessions API ----------


@pytest.fixture
def gateway(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, use_local_verifier: Any, clock: Clock, tmp_path: Path
) -> Iterator[TestClient]:
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    gateway_config.get_settings.cache_clear()

    def no_upstream(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected upstream call to {request.url}")

    transport = httpx.MockTransport(no_upstream)
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=transport))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    with TestClient(gateway_main.create_app()) as client:
        yield client
    gateway_config.get_settings.cache_clear()


def test_sessions_api_is_scoped_to_the_caller(
    gateway: TestClient, make_token: Callable[..., str], principal_factory: Callable[..., Principal]
) -> None:
    memory: ChatMemory = gateway.app.state.memory
    assert memory.max_messages == 12  # HISTORY_MAX_MESSAGES default
    alice = principal_factory(tenant_id="tenant-a", user_id="user-1")
    gateway.portal.call(
        memory.append_exchange, alice, "s1", "How long is the warranty?", "Two years [1].", SOURCES, False
    )
    a = {"Authorization": f"Bearer {make_token(tenant_id='tenant-a', user_id='user-1')}"}
    b = {"Authorization": f"Bearer {make_token(tenant_id='tenant-a', user_id='user-2', role='member')}"}

    listed = gateway.get("/api/sessions", headers=a)
    assert listed.status_code == 200
    assert listed.json() == [
        {"session_id": "s1", "title": "How long is the warranty?", "updated_at": 1_800_000_010.0}
    ]
    messages = gateway.get("/api/sessions/s1/messages", headers=a)
    assert messages.status_code == 200 and [m["role"] for m in messages.json()] == ["user", "assistant"]

    # user B sees nothing of A's, and can't delete it
    assert gateway.get("/api/sessions", headers=b).json() == []
    assert gateway.get("/api/sessions/s1/messages", headers=b).status_code == 404
    assert gateway.delete("/api/sessions/s1", headers=b).status_code == 204
    assert gateway.get("/api/sessions/s1/messages", headers=a).status_code == 200

    deleted = gateway.delete("/api/sessions/s1", headers=a)
    assert deleted.status_code == 204 and deleted.content == b""
    assert gateway.get("/api/sessions/s1/messages", headers=a).status_code == 404
    assert gateway.get("/api/sessions", headers=a).json() == []


def test_sessions_api_errors(
    gateway: TestClient, make_token: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a = {"Authorization": f"Bearer {make_token()}"}
    unknown = gateway.get("/api/sessions/no-such-session/messages", headers=a)
    assert unknown.status_code == 404 and unknown.json() == {"detail": "session not found"}
    assert gateway.get("/api/sessions/bad:id/messages", headers=a).status_code == 422
    assert gateway.delete(f"/api/sessions/{'x' * 65}", headers=a).status_code == 422
    assert gateway.get("/api/sessions").status_code == 401

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RedisConnectionError("redis is down")

    monkeypatch.setattr(gateway.app.state.memory.redis, "lrange", broken)
    down = gateway.get("/api/sessions/s1/messages", headers=a)
    assert down.status_code == 503 and down.json() == {"detail": "redis unavailable"}
