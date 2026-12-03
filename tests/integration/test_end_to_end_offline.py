"""Step 7.2: the whole flow offline, with all four services in-process.

Auth (SQLite), ingestion (SQLite + the in-memory Qdrant + fake embeddings), retrieval (the same Qdrant,
fake reranker) and the gateway (fakeredis, stub LLMs) talk through httpx.ASGITransport, one per
service. ASGITransport doesn't run lifespans, so the fixture does their startup work: auth's signing
key, both databases, the Qdrant collections, and one verifier with auth's public key for every
service. Nothing touches the network: a guard makes any DNS lookup or outside connection fail.
"""

import json
import socket
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from auth_service import config as auth_config
from auth_service import db as auth_db
from auth_service import keys
from auth_service import main as auth_main
from auth_service.models import Base as AuthBase
from common.security import JWTVerifier, set_verifier
from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service.clients import ServiceClients
from ingestion_service import cache_client
from ingestion_service import config as ingestion_config
from ingestion_service import db as ingestion_db
from ingestion_service import main as ingestion_main
from ingestion_service.models import Base as IngestionBase
from retrieval_service import config as retrieval_config
from retrieval_service import main as retrieval_main

QUESTION = "How long is the warranty on the X200 headphones?"
MANUAL = b"""# X200 Wireless Headphones Manual

## Battery
The X200 battery lasts 30 hours with noise cancellation on and 40 hours with it off.

## Warranty
The X200 has a two-year limited warranty covering manufacturing defects. Keep your receipt.

## Troubleshooting
If the headphones do not pair, hold the power button for ten seconds to reset Bluetooth.
"""
REGISTER = {
    "tenant_name": "Offline Acme",
    "full_name": "Ada Offline",
    "email": "ada@offline.example",
    "password": "river-stone-2048x",
}
COOKIE = "docmind_refresh"
SERVICE_PORTS = {5432, 6379, 6333, 6334, 8000, 8001, 8002, 8003}  # the Docker stack's published ports
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


# ---------- no network ----------


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any DNS lookup, any outside connection, and any connection to a Docker service port.

    Loopback connections on other ports stay allowed: on Windows the event loop's own wake-up
    socket pair is made that way.
    """
    real_getaddrinfo, real_connect, real_connect_ex = (
        socket.getaddrinfo,
        socket.socket.connect,
        socket.socket.connect_ex,
    )

    def blocked(address: Any) -> bool:
        if not isinstance(address, tuple):  # AF_UNIX paths and the like
            return False
        host, port = address[0], address[1]
        return host not in LOCAL_HOSTS or port in SERVICE_PORTS

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in LOCAL_HOSTS and host is not None:
            raise OSError(f"network access in an offline test: DNS lookup of {host!r}")
        return real_getaddrinfo(host, port, *args, **kwargs)

    def connect(self: socket.socket, address: Any) -> Any:
        if blocked(address):
            raise OSError(f"network access in an offline test: connect to {address!r}")
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        if blocked(address):
            raise OSError(f"network access in an offline test: connect to {address!r}")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


# ---------- stub LLMs ----------


class StubPlanner:
    """Always retrieves, with the user's message as the standalone question."""

    model = "stub-planner"

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        latest = messages[-1]["content"].split("<latest_message>\n", 1)[-1].split("\n</latest_message>", 1)[0]
        return json.dumps({"needs_retrieval": True, "standalone_question": latest.strip(), "sub_queries": []})

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        yield ""


class StubAnswerLLM:
    """Answers with a [1] citation when it was given sources; records every prompt."""

    model = "stub-answer"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        return ""

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        prompt = messages[-1]["content"]
        self.prompts.append(prompt)
        if '<source id="1"' in prompt:
            answer = "The X200 has a two-year limited warranty [1]."
        else:
            answer = "The documents don't cover that."
        for i, word in enumerate(answer.split(" ")):
            yield word if i == 0 else " " + word


# ---------- the in-process stack ----------


class Router(httpx.AsyncBaseTransport):
    """The gateway's transport: one ASGITransport per service, chosen by host; counts the calls."""

    def __init__(self, apps: dict[str, Any]) -> None:
        self.transports = {host: httpx.ASGITransport(app=app) for host, app in apps.items()}
        self.calls: Counter[str] = Counter()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls[request.url.host] += 1
        return await self.transports[request.url.host].handle_async_request(request)


@dataclass
class Offline:
    gateway: TestClient
    calls: Counter[str]
    answer_llm: StubAnswerLLM


def _create_tables(base: Any, async_url: str) -> None:
    engine = sa.create_engine(async_url.replace("sqlite+aiosqlite://", "sqlite://", 1))
    base.metadata.create_all(engine)
    engine.dispose()


@pytest.fixture
def offline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    no_network: None,
    fake_embeddings: Any,
    fake_reranker: Any,
    qdrant_mem: QdrantClient,  # both collections are created here
    fake_redis: Any,
) -> Iterator[Offline]:
    # Auth and ingestion both read DATABASE_URL: give each its own file by caching each service's
    # settings while the variable points at its database.
    auth_url = f"sqlite+aiosqlite:///{(tmp_path / 'auth.db').as_posix()}"
    ingestion_url = f"sqlite+aiosqlite:///{(tmp_path / 'ingestion.db').as_posix()}"
    monkeypatch.setenv("JWT_PRIVATE_KEY_PATH", str(tmp_path / "jwt_private.pem"))
    monkeypatch.setenv("DATABASE_URL", auth_url)
    auth_config.get_settings.cache_clear()
    auth_settings = auth_config.get_settings()
    monkeypatch.setenv("DATABASE_URL", ingestion_url)
    ingestion_config.get_settings.cache_clear()
    assert ingestion_config.get_settings().database_url == ingestion_url
    assert auth_config.get_settings().database_url == auth_url
    auth_db.reset_engine()
    ingestion_db.reset_engine()
    _create_tables(AuthBase, auth_url)
    _create_tables(IngestionBase, ingestion_url)

    # what the services' lifespans would do: auth's key, and every service verifying auth's tokens
    keys.init_keys(auth_settings.jwt_private_key_path)
    set_verifier(
        JWTVerifier(
            issuer=auth_settings.jwt_issuer, audience=auth_settings.jwt_audience, public_key=keys.public_key()
        )
    )

    retrieval_config.get_settings.cache_clear()
    apps = {
        "auth": auth_main.create_app(),
        "ingestion": ingestion_main.create_app(),
        "retrieval": retrieval_main.create_app(),
    }
    # ingestion's cache invalidation (POST /internal/cache/invalidate) reaches the in-process retrieval
    monkeypatch.setattr(cache_client, "_transport", httpx.ASGITransport(app=apps["retrieval"]))

    for name, host in (("AUTH_URL", "auth"), ("INGESTION_URL", "ingestion"), ("RETRIEVAL_URL", "retrieval")):
        monkeypatch.setenv(name, f"http://{host}")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    gateway_config.get_settings.cache_clear()
    router = Router(apps)
    planner, answer = StubPlanner(), StubAnswerLLM()
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=router))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    monkeypatch.setattr(
        gateway_main, "build_llm", lambda s, model: answer if model == s.llm_model else planner
    )

    with TestClient(gateway_main.create_app()) as gateway:
        yield Offline(gateway, router.calls, answer)
    auth_db.reset_engine()
    ingestion_db.reset_engine()
    for settings in (auth_config, ingestion_config, retrieval_config, gateway_config):
        settings.get_settings.cache_clear()


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


@dataclass
class ChatResult:
    stages: list[str]  # the event types, with status stages spelled out (token events collapsed)
    sources: list[dict]
    answer: str
    done: dict


def chat(gateway: TestClient, headers: dict[str, str], session_id: str) -> ChatResult:
    resp = gateway.post("/api/chat", json={"session_id": session_id, "message": QUESTION}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    stages: list[str] = []
    for event, data in events:
        stage = f"status:{data['stage']}" if event == "status" else event
        if not (stage == "token" and stages[-1:] == ["token"]):
            stages.append(stage)
    sources = next((data["items"] for event, data in events if event == "sources"), [])
    answer = "".join(data["text"] for event, data in events if event == "token")
    assert events[-1][0] == "done", events[-1]
    return ChatResult(stages, sources, answer, events[-1][1])


# ---------- the tests ----------


def test_the_network_guard_blocks_outside_connections(no_network: None) -> None:
    with pytest.raises(OSError, match="offline test"):
        socket.getaddrinfo("example.com", 443)
    with pytest.raises(OSError, match="offline test"):
        socket.create_connection(("127.0.0.1", 5432), timeout=1)  # the Docker Postgres port


def test_offline_end_to_end(offline: Offline) -> None:
    gw = offline.gateway

    # 1. register: an access token in the body, the refresh token only in the httpOnly cookie
    resp = gw.post("/api/auth/register", json=REGISTER)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    first_cookie = gw.cookies.get(COOKIE)
    assert first_cookie and "httponly" in resp.headers["set-cookie"].lower()
    auth = {"Authorization": f"Bearer {body['access_token']}"}
    me = gw.get("/api/auth/me", headers=auth).json()
    assert (me["user"]["email"], me["user"]["role"], me["tenant"]["name"]) == (
        REGISTER["email"], "admin", REGISTER["tenant_name"],
    )  # fmt: skip

    # 2. upload, 3. the job is done and the document is listed with its chunks
    resp = gw.post(
        "/api/documents", files=[("files", ("x200-manual.md", MANUAL, "text/markdown"))], headers=auth
    )
    assert resp.status_code == 202, resp.text
    (job,) = resp.json()["jobs"]
    status = gw.get(f"/api/jobs/{job['job_id']}", headers=auth).json()
    assert status["status"] == "done" and status["total_chunks"] > 0, status
    (doc,) = gw.get("/api/documents", headers=auth).json()
    assert (doc["id"], doc["status"], doc["chunk_count"]) == (
        job["document_id"],
        "ready",
        status["total_chunks"],
    )

    # 4. /api/chat streams an answer that cites [1], grounded in the uploaded document
    first = chat(gw, auth, "s1")
    assert first.stages == [
        "status:planning", "status:retrieving", "sources", "status:generating", "token", "done",
    ]  # fmt: skip
    assert first.sources and first.sources[0]["n"] == 1
    assert {s["doc_id"] for s in first.sources} == {doc["id"]} and first.sources[0][
        "source"
    ] == "x200-manual.md"
    assert "[1]" in first.answer
    assert (
        first.done["cited"] == [1] and first.done["invalid_citations"] == [] and first.done["cached"] is False
    )
    assert "two-year limited warranty" in offline.answer_llm.prompts[-1]  # the real chunk reached the prompt

    # 5. the same question again (new session) comes from the semantic cache
    calls_to_llm = len(offline.answer_llm.prompts)
    second = chat(gw, auth, "s2")
    assert second.stages == ["status:cache_hit", "sources", "token", "done"]
    assert second.done["cached"] is True and second.done["cache_similarity"] >= 0.9
    assert second.answer == first.answer and second.done["cited"] == [1]
    assert len(offline.answer_llm.prompts) == calls_to_llm  # the model wasn't asked again

    # 6. delete the document, 7. the same question is no longer cached
    assert gw.delete(f"/api/documents/{doc['id']}", headers=auth).status_code == 204
    assert gw.get("/api/documents", headers=auth).json() == []
    third = chat(gw, auth, "s3")
    assert third.done["cached"] is False and "status:cache_hit" not in third.stages
    assert third.sources == [] and third.done["cited"] == []  # the chunks are gone too

    # the three exchanges were saved as three sessions
    sessions = {s["session_id"] for s in gw.get("/api/sessions", headers=auth).json()}
    assert sessions == {"s1", "s2", "s3"}

    # 8. refresh-token rotation: a new access token and a new cookie each time
    resp = gw.post("/api/auth/refresh")
    assert resp.status_code == 200, resp.text
    second_cookie = gw.cookies.get(COOKIE)
    assert second_cookie and second_cookie != first_cookie
    assert resp.json()["access_token"] != body["access_token"]
    auth = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    assert gw.get("/api/auth/me", headers=auth).status_code == 200

    # 9. logout clears the cookie; no refresh token from this session works any more
    resp = gw.post("/api/auth/logout")
    assert resp.status_code == 204
    assert gw.cookies.get(COOKIE) is None
    assert gw.post("/api/auth/refresh").status_code == 401
    for old in (first_cookie, second_cookie):  # rotated away, and revoked by the logout
        assert gw.post("/api/auth/refresh", headers={"Cookie": f"{COOKIE}={old}"}).status_code == 401

    # every request went through the real services, in-process
    assert offline.calls["auth"] > 0 and offline.calls["ingestion"] > 0 and offline.calls["retrieval"] > 0
