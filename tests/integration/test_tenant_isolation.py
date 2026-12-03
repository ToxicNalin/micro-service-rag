"""Step 7.1: tenant isolation, one or more tests per invariant of PROJECT_SPEC.md §1.5 (I1-I6, I10).

The services run in-process on fakes: ingestion (SQLite) and retrieval share one in-memory Qdrant with
fake embeddings and a fake reranker; ingestion's cache invalidations reach the real retrieval app; the
gateway (fakeredis, stub LLMs) calls the real retrieval app and records what it sends to auth and
ingestion. Tokens are signed with the test key. The auth service, which signs and verifies its own
tokens, gets a separate fixture.
"""

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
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
from auth_service import main as auth_main
from auth_service.models import Base as AuthBase
from common import vectorstore
from common.settings import clear_settings_caches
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
from tests.conftest import TEST_INTERNAL_TOKEN

TENANT_A, TENANT_B = str(uuid.uuid4()), str(uuid.uuid4())
ADMIN_A, MEMBER_A, ADMIN_B, MEMBER_B = (str(uuid.uuid4()) for _ in range(4))
PASSWORD = "river-stone-2048x"

A_SECRET = "The Zorblax-7 valve opens at exactly 42 kPa during the Halvorsen calibration cycle."
A_DOC = f"# Zorblax Datasheet\n\n## Operation\n{A_SECRET}\n"
B_DOC = "# Beta Handbook\n\n## Valves\nOur pressure valve opens at ten bar. Calibration happens yearly.\n"
SECRET_WORDS = ("Zorblax", "Halvorsen")


def _sync_url(async_url: str) -> str:
    return async_url.replace("sqlite+aiosqlite://", "sqlite://", 1)


# ---------- stub LLMs and fake upstream services for the gateway ----------


class StubPlanner:
    """Always retrieves, with the user's message as the standalone question."""

    model = "stub-planner"

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        latest = re.search(r"<latest_message>\n(.*)\n</latest_message>", messages[-1]["content"], re.S)
        question = latest.group(1).strip() if latest else ""
        return json.dumps({"needs_retrieval": True, "standalone_question": question, "sub_queries": []})

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        yield ""


class StubAnswerLLM:
    """Cites [1] when it was given sources (so the answer is cached) and records every prompt."""

    model = "stub-answer"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        return ""

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        prompt = messages[-1]["content"]
        self.prompts.append(prompt)
        answer = "According to the documents, see [1]." if '<source id="1"' in prompt else "Not covered."
        for i, word in enumerate(answer.split(" ")):
            yield word if i == 0 else " " + word


TOKENS = {
    "access_token": "upstream-access",
    "token_type": "bearer",
    "expires_in": 900,
    "refresh_token": "upstream-refresh",
    "refresh_expires_in": 3600,
}


class Router(httpx.AsyncBaseTransport):
    """Send each service's requests to its own transport, chosen by host (http://auth, http://retrieval...)."""

    def __init__(self, routes: dict[str, httpx.AsyncBaseTransport], default: httpx.AsyncBaseTransport):
        self.routes, self.default = routes, default

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.routes.get(request.url.host, self.default).handle_async_request(request)


@dataclass
class Stack:
    ingestion: TestClient
    retrieval: TestClient
    gateway: TestClient
    mem: QdrantClient
    redis: Any
    answer_llm: StubAnswerLLM
    upstream: list[httpx.Request]  # what the gateway sent to auth and ingestion (both mocked)


@pytest.fixture
def stack(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sqlite_url: str,
    fake_embeddings: Any,
    fake_reranker: Any,
    qdrant_mem: QdrantClient,
    use_local_verifier: Any,
    fake_redis: Any,
) -> Iterator[Stack]:
    # ingestion: its own SQLite database; the shared in-memory Qdrant comes from qdrant_mem
    monkeypatch.setenv("DATABASE_URL", sqlite_url)
    ingestion_config.get_settings.cache_clear()
    ingestion_db.reset_engine()
    engine = sa.create_engine(_sync_url(sqlite_url))
    IngestionBase.metadata.create_all(engine)
    engine.dispose()

    # retrieval: ingestion's cache invalidations (POST /internal/cache/invalidate) reach the real app
    retrieval_config.get_settings.cache_clear()
    retrieval_app = retrieval_main.create_app()
    monkeypatch.setattr(cache_client, "_transport", httpx.ASGITransport(app=retrieval_app))

    # gateway: real retrieval, recorded auth/ingestion mocks, fakeredis, stub LLMs
    for name, host in (("AUTH_URL", "auth"), ("INGESTION_URL", "ingestion"), ("RETRIEVAL_URL", "retrieval")):
        monkeypatch.setenv(name, f"http://{host}")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    gateway_config.get_settings.cache_clear()
    upstream: list[httpx.Request] = []

    def mocked_service(request: httpx.Request) -> httpx.Response:
        upstream.append(request)
        path = request.url.path
        if path in ("/auth/register", "/auth/login"):
            return httpx.Response(201 if path.endswith("register") else 200, json=TOKENS)
        if request.method == "DELETE" or path.endswith("/change-password"):
            return httpx.Response(204)
        return httpx.Response(200, json=[] if request.method == "GET" else {})

    transport = Router(
        {"retrieval": httpx.ASGITransport(app=retrieval_app)}, default=httpx.MockTransport(mocked_service)
    )
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: ServiceClients(s, transport=transport))
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    planner, answer = StubPlanner(), StubAnswerLLM()
    monkeypatch.setattr(
        gateway_main, "build_llm", lambda s, model: answer if model == s.llm_model else planner
    )

    with (
        TestClient(retrieval_app) as retrieval,
        TestClient(ingestion_main.create_app()) as ingestion,
        TestClient(gateway_main.create_app()) as gateway,
    ):
        yield Stack(ingestion, retrieval, gateway, qdrant_mem, fake_redis, answer, upstream)
    ingestion_db.reset_engine()
    for settings in (ingestion_config, retrieval_config, gateway_config):
        settings.get_settings.cache_clear()


@pytest.fixture
def h(make_token: Callable[..., str]) -> dict[str, dict[str, str]]:
    """Bearer headers for an admin and a member of each tenant (signed with the test key)."""

    def bearer(tenant: str, user: str, role: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {make_token(tenant, user, role, f'{user[:8]}@example.test')}"}

    return {
        "admin_a": bearer(TENANT_A, ADMIN_A, "admin"),
        "member_a": bearer(TENANT_A, MEMBER_A, "member"),
        "admin_b": bearer(TENANT_B, ADMIN_B, "admin"),
        "member_b": bearer(TENANT_B, MEMBER_B, "member"),
    }


def upload(
    stack: Stack, headers: dict[str, str], files: dict[str, str], **request: Any
) -> list[dict[str, str]]:
    """Upload Markdown files to ingestion; every job must be done when the response returns."""
    resp = stack.ingestion.post(
        "/documents",
        files=[("files", (name, text.encode(), "text/markdown")) for name, text in files.items()],
        headers={**headers, **request.pop("extra_headers", {})},
        **request,
    )
    assert resp.status_code == 202, resp.text
    jobs = resp.json()["jobs"]
    for job in jobs:
        status = stack.ingestion.get(f"/jobs/{job['job_id']}", headers=headers).json()["status"]
        assert status == "done", (job, status)
    return jobs


def search(stack: Stack, headers: dict[str, str], query: str, **body: Any) -> list[dict]:
    resp = stack.retrieval.post("/search", json={"query": query, "top_k": 10, **body}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def chat(stack: Stack, headers: dict[str, str], session_id: str, message: str) -> dict:
    """POST /api/chat and return the `done` event's data."""
    resp = stack.gateway.post(
        "/api/chat", json={"session_id": session_id, "message": message}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    done = [data for event, data in parse_sse(resp.text) if event == "done"]
    assert done, resp.text
    return done[0]


def cache_count(stack: Stack, tenant: str) -> int:
    collection = retrieval_config.get_settings().cache_collection
    return stack.mem.count(collection, count_filter=vectorstore.tenant_filter(tenant), exact=True).count


def rejects_tenant_id(resp: httpx.Response) -> bool:
    """A 422 whose errors include `extra_forbidden` for the body's tenant_id."""
    if resp.status_code != 422:
        return False
    errors = resp.json()["detail"]
    return any(e.get("type") == "extra_forbidden" and e.get("loc", [])[-1:] == ["tenant_id"] for e in errors)


# ---------- the auth service (its own keys and tokens) ----------


@pytest.fixture
def auth_api(monkeypatch: pytest.MonkeyPatch, sqlite_url: str, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", sqlite_url)
    monkeypatch.setenv("JWT_PRIVATE_KEY_PATH", str(tmp_path / "jwt_private.pem"))
    auth_config.get_settings.cache_clear()
    auth_db.reset_engine()
    engine = sa.create_engine(_sync_url(sqlite_url))
    AuthBase.metadata.create_all(engine)
    engine.dispose()
    with TestClient(auth_main.create_app()) as client:
        yield client
    auth_db.reset_engine()
    auth_config.get_settings.cache_clear()


@dataclass
class AuthUser:
    headers: dict[str, str]
    user_id: str
    tenant_id: str
    email: str


def _me(api: TestClient, token: str, email: str) -> AuthUser:
    headers = {"Authorization": f"Bearer {token}"}
    me = api.get("/auth/me", headers=headers).json()
    return AuthUser(headers, me["user"]["id"], me["tenant"]["id"], email)


def register(api: TestClient, org: str) -> AuthUser:
    email = f"admin@{org.lower()}.example"
    body = {"tenant_name": f"{org} Corp", "full_name": f"{org} Admin", "email": email, "password": PASSWORD}
    resp = api.post("/auth/register", json=body)
    assert resp.status_code == 201, resp.text
    return _me(api, resp.json()["access_token"], email)


def add_member(api: TestClient, admin: AuthUser, name: str) -> AuthUser:
    email = f"{name.lower()}@{admin.email.split('@')[1]}"
    body = {"email": email, "full_name": name, "password": PASSWORD, "role": "member"}
    assert api.post("/users", json=body, headers=admin.headers).status_code == 201
    token = api.post("/auth/login", json={"email": email, "password": PASSWORD}).json()["access_token"]
    return _me(api, token, email)


# ======================================================================================================
# I1: the tenant comes only from the verified token
# ======================================================================================================

# (method, path) -> a valid body; each is sent once with "tenant_id" added (must be 422) and once as is
GATEWAY_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/api/auth/register"): {
        "tenant_name": "Gamma Corp", "full_name": "Gil", "email": "gil@gamma.example", "password": PASSWORD,
    },
    ("POST", "/api/auth/login"): {"email": "gil@gamma.example", "password": PASSWORD},
    ("POST", "/api/auth/change-password"): {"current_password": PASSWORD, "new_password": "new-river-2049x"},
    ("POST", "/api/users"): {
        "email": "max@a.example", "full_name": "Max", "password": PASSWORD, "role": "member",
    },
    ("PATCH", "/api/users/{user_id}"): {"role": "member"},
    ("POST", "/api/chat"): {"session_id": "i1chat", "message": "What is the warranty?"},
    ("POST", "/api/ask"): {"session_id": "i1ask", "message": "What is the warranty?"},
}  # fmt: skip
RETRIEVAL_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/search"): {"query": "warranty"},
    ("POST", "/cache/lookup"): {"question": "What is the warranty?"},
    ("POST", "/cache/store"): {"question": "What is the warranty?", "answer": "Two years [1].", "sources": [],
                               "model": "test"},
}  # fmt: skip
AUTH_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/auth/register"): {
        "tenant_name": "Gamma Corp", "full_name": "Gil", "email": "gil@gamma.example", "password": PASSWORD,
    },
    ("POST", "/auth/login"): {"email": "admin@alpha.example", "password": PASSWORD},
    ("POST", "/auth/refresh"): {"refresh_token": "not-a-real-token"},
    ("POST", "/auth/logout"): {"refresh_token": "not-a-real-token"},
    ("POST", "/auth/change-password"): {
        "current_password": "wrong-password-1", "new_password": "new-river-2049x",
    },
    ("POST", "/users"): {
        "email": "max@alpha.example", "full_name": "Max", "password": PASSWORD, "role": "member",
    },
    ("PATCH", "/users/{user_id}"): {"full_name": "Renamed Member"},
}  # fmt: skip
# the one body that legitimately names a tenant: a service-to-service call guarded by X-Internal-Token
INTERNAL_BODIES = {("POST", "/internal/cache/invalidate")}


def _json_request_bodies(app: Any) -> dict[tuple[str, str], dict]:
    """Every (method, path) with a JSON request body in the app's OpenAPI schema, with its schema."""
    spec = app.openapi()
    components = spec.get("components", {}).get("schemas", {})
    bodies = {}
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            media = operation.get("requestBody", {}).get("content", {}).get("application/json")
            if media:
                ref = media["schema"].get("$ref", "")
                bodies[(method.upper(), path)] = components.get(ref.rsplit("/", 1)[-1], media["schema"])
    return bodies


def test_i1_every_json_request_body_forbids_extra_fields() -> None:
    apps = {
        "auth": auth_main.create_app(),
        "ingestion": ingestion_main.create_app(),
        "retrieval": retrieval_main.create_app(),
        "gateway": gateway_main.create_app(),
    }
    found = {name: _json_request_bodies(app) for name, app in apps.items()}
    for name, bodies in found.items():
        for route, schema in bodies.items():
            assert schema.get("additionalProperties") is False, f"{name} {route} accepts extra fields"
    # every body is covered by the tenant_id tests below (a new route must be added there)
    assert set(found["auth"]) == set(AUTH_BODIES)
    assert set(found["ingestion"]) == set()  # uploads are multipart; see the form-field test
    assert set(found["retrieval"]) == set(RETRIEVAL_BODIES) | INTERNAL_BODIES
    assert set(found["gateway"]) == set(GATEWAY_BODIES)


def test_i1_gateway_and_retrieval_bodies_reject_a_tenant_id(stack: Stack, h: dict) -> None:
    some_user = str(uuid.uuid4())
    for (method, path), body in GATEWAY_BODIES.items():
        url = path.format(user_id=some_user)
        sent = len(stack.upstream)
        resp = stack.gateway.request(method, url, json={**body, "tenant_id": TENANT_B}, headers=h["admin_a"])
        assert rejects_tenant_id(resp), (path, resp.status_code, resp.text)
        assert len(stack.upstream) == sent, f"{path}: a rejected body was forwarded"
        ok = stack.gateway.request(method, url, json=body, headers=h["admin_a"])
        assert ok.status_code < 400, (path, ok.status_code, ok.text)  # only the extra field was wrong

    for (method, path), body in RETRIEVAL_BODIES.items():
        resp = stack.retrieval.request(
            method, path, json={**body, "tenant_id": TENANT_B}, headers=h["admin_a"]
        )
        assert rejects_tenant_id(resp), (path, resp.status_code, resp.text)
        assert stack.retrieval.request(method, path, json=body, headers=h["admin_a"]).status_code == 200


def test_i1_auth_bodies_reject_a_tenant_id(auth_api: TestClient) -> None:
    alpha = register(auth_api, "Alpha")
    beta = register(auth_api, "Beta")
    member = add_member(auth_api, alpha, "Mia")
    for (method, path), body in AUTH_BODIES.items():
        url = path.format(user_id=member.user_id)
        resp = auth_api.request(
            method, url, json={**body, "tenant_id": beta.tenant_id}, headers=alpha.headers
        )
        assert rejects_tenant_id(resp), (path, resp.status_code, resp.text)
        ok = auth_api.request(method, url, json=body, headers=alpha.headers)
        assert ok.status_code != 422, (path, ok.text)
    # nothing was created in, or moved to, tenant Beta
    beta_users = auth_api.get("/users", headers=beta.headers).json()
    assert [u["email"] for u in beta_users] == [beta.email]


def test_i1_internal_invalidation_is_the_only_body_with_a_tenant(stack: Stack, h: dict) -> None:
    url, body = "/internal/cache/invalidate", {"tenant_id": TENANT_A}
    internal = {"X-Internal-Token": TEST_INTERNAL_TOKEN}
    assert stack.retrieval.post(url, json=body).status_code in (401, 403)
    assert stack.retrieval.post(url, json=body, headers=h["admin_a"]).status_code in (
        401,
        403,
    )  # a user token
    assert stack.retrieval.post(url, json=body, headers={"X-Internal-Token": "wrong"}).status_code in (
        401,
        403,
    )
    assert stack.retrieval.post(url, json={**body, "tenant": TENANT_B}, headers=internal).status_code == 422
    assert stack.retrieval.post(url, json=body, headers=internal).status_code == 200


def test_i1_tenant_in_query_headers_or_form_fields_is_ignored(stack: Stack, h: dict) -> None:
    (job,) = upload(
        stack,
        h["admin_a"],
        {"zorblax.md": A_DOC},
        data={"tenant_id": TENANT_B},
        params={"tenant_id": TENANT_B},
        extra_headers={"X-Tenant-ID": TENANT_B, "X-Tenant": TENANT_B},
    )
    a_docs = stack.ingestion.get("/documents", headers=h["admin_a"]).json()
    assert [d["id"] for d in a_docs] == [job["document_id"]]
    b_docs = stack.ingestion.get(
        "/documents", params={"tenant_id": TENANT_A}, headers={**h["admin_b"], "X-Tenant-ID": TENANT_A}
    ).json()
    assert b_docs == []
    points, _ = stack.mem.scroll("documents", limit=100, with_payload=True)
    assert points and {p.payload["tenant_id"] for p in points} == {TENANT_A}  # type: ignore[index]

    resp = stack.retrieval.post(
        "/search",
        params={"tenant_id": TENANT_A},
        json={"query": A_SECRET},
        headers={**h["admin_b"], "X-Tenant-ID": TENANT_A},
    )
    assert resp.status_code == 200 and resp.json()["results"] == []


# ======================================================================================================
# I2: every Qdrant query is tenant-filtered
# ======================================================================================================


def test_i2_other_tenant_searching_the_exact_sentence_gets_nothing(stack: Stack, h: dict) -> None:
    (a_job,) = upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    (b_job,) = upload(stack, h["admin_b"], {"beta.md": B_DOC})

    own = search(stack, h["member_a"], A_SECRET)
    assert own and own[0]["doc_id"] == a_job["document_id"]  # control: A finds its own sentence

    theirs = search(stack, h["member_b"], A_SECRET)
    assert theirs, "B should still get its own (weaker) matches"
    assert {r["doc_id"] for r in theirs} == {b_job["document_id"]}
    assert not any(word in r["text"] + r["context"] for r in theirs for word in SECRET_WORDS)
    # naming A's document explicitly doesn't reach across tenants either
    assert search(stack, h["member_b"], A_SECRET, doc_ids=[a_job["document_id"]]) == []


def test_i2_other_tenants_text_never_reaches_the_prompt(stack: Stack, h: dict) -> None:
    upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    upload(stack, h["admin_b"], {"beta.md": B_DOC})

    # B types A's sentence, so it is in B's own question; what retrieval supplied must not contain it
    resp = stack.gateway.post(
        "/api/ask", json={"session_id": "b1", "message": A_SECRET}, headers=h["member_b"]
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cached"] is False and body["sources"]
    supplied = json.dumps([body["answer"], body["sources"], body["contexts"]])
    assert not any(word in supplied for word in SECRET_WORDS)
    sources_block = stack.answer_llm.prompts[-1].rsplit("Question:", 1)[0]
    assert "<source " in sources_block and not any(word in sources_block for word in SECRET_WORDS)

    stack.gateway.post("/api/ask", json={"session_id": "a1", "message": A_SECRET}, headers=h["member_a"])
    assert "Zorblax" in stack.answer_llm.prompts[-1].rsplit("Question:", 1)[0]  # control: A's sources have it


# ======================================================================================================
# I3: BM25 statistics are per tenant
# ======================================================================================================


def _b_sparse_scores(stack: Stack, h: dict, monkeypatch: pytest.MonkeyPatch, query: str) -> tuple:
    """B's /search results, and the raw scores of the sparse prefetch exactly as retrieval built it."""
    real = vectorstore.client()
    calls: list[dict] = []

    class Spy:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def query_points(self, *args: Any, **kwargs: Any) -> Any:
            calls.append(kwargs)
            return real.query_points(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(vectorstore, "client", lambda: Spy())
        results = search(stack, h["member_b"], query)
    sparse = next(p for p in calls[0]["prefetch"] if p.using == "sparse")
    points = real.query_points(
        collection_name=calls[0]["collection_name"],
        query=sparse.query,
        using="sparse",
        query_filter=sparse.filter,
        search_params=sparse.params,
        limit=100,
    ).points
    ranking = [(r["id"], r["fused_score"], r["relevance"]) for r in results]
    return ranking, {str(p.id): p.score for p in points}


def test_i3_other_tenants_uploads_dont_change_sparse_scores(
    stack: Stack, h: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload(stack, h["admin_b"], {"valves.md": B_DOC, "pumps.md": "# Pumps\n\nThe pump manual covers seals."})
    query = "pressure valve calibration"
    ranking_before, scores_before = _b_sparse_scores(stack, h, monkeypatch, query)
    assert scores_before

    flood = {
        f"flood-{i}.md": f"# Note {i}\n\npressure valve calibration pressure valve calibration note {i}"
        for i in range(20)
    }
    assert len(upload(stack, h["admin_a"], flood)) == 20
    ranking_after, scores_after = _b_sparse_scores(stack, h, monkeypatch, query)
    assert scores_after == scores_before
    assert ranking_after == ranking_before

    # control: with one shared IDF, A's 20 documents DO change B's scores, so the test can fail
    monkeypatch.setenv("PER_TENANT_IDF", "false")
    clear_settings_caches()
    _, shared_scores = _b_sparse_scores(stack, h, monkeypatch, query)
    assert shared_scores.keys() == scores_before.keys() and shared_scores != scores_before


# ======================================================================================================
# I4: another tenant's objects are 404, never 403
# ======================================================================================================


def test_i4_other_tenants_document_and_job_are_404(stack: Stack, h: dict) -> None:
    (job,) = upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    doc_url, job_url = f"/documents/{job['document_id']}", f"/jobs/{job['job_id']}"
    chunks = vectorstore.count_doc_points(TENANT_A, job["document_id"])
    assert chunks > 0

    for headers in (h["admin_b"], h["member_b"]):
        assert stack.ingestion.get(doc_url, headers=headers).status_code == 404
        assert stack.ingestion.get(job_url, headers=headers).status_code == 404
        assert stack.ingestion.get("/documents", headers=headers).json() == []
    resp = stack.ingestion.delete(doc_url, headers=h["admin_b"])
    assert resp.status_code == 404 and resp.json() == {"detail": "document not found"}

    # the failed delete changed nothing
    assert stack.ingestion.get(doc_url, headers=h["member_a"]).status_code == 200
    assert vectorstore.count_doc_points(TENANT_A, job["document_id"]) == chunks
    # an unknown id gives the same answer, so a 404 tells B nothing
    unknown = stack.ingestion.get(f"/documents/{uuid.uuid4()}", headers=h["admin_b"])
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "document not found"})


def test_i4_other_tenants_user_is_404(auth_api: TestClient) -> None:
    alpha, beta = register(auth_api, "Alpha"), register(auth_api, "Beta")
    beta_member = add_member(auth_api, beta, "Bo")
    for target in (beta.user_id, beta_member.user_id):
        patch = auth_api.patch(
            f"/users/{target}", json={"role": "admin", "is_active": False}, headers=alpha.headers
        )
        assert (patch.status_code, patch.json()) == (404, {"detail": "user not found"})
        assert auth_api.delete(f"/users/{target}", headers=alpha.headers).status_code == 404
    unknown = auth_api.patch(f"/users/{uuid.uuid4()}", json={"role": "admin"}, headers=alpha.headers)
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "user not found"})

    assert {u["email"] for u in auth_api.get("/users", headers=alpha.headers).json()} == {alpha.email}
    users = {u["email"]: u for u in auth_api.get("/users", headers=beta.headers).json()}
    assert users[beta_member.email]["role"] == "member" and users[beta_member.email]["is_active"] is True
    assert users[beta.email]["role"] == "admin" and users[beta.email]["is_active"] is True


# ======================================================================================================
# I5: every Redis key holding tenant data starts with t:{tenant_id}:
# ======================================================================================================


async def _all_keys(redis: Any) -> list[str]:
    return [key async for key in redis.scan_iter("*")]


def test_i5_every_redis_key_is_prefixed_with_its_own_tenant(stack: Stack, h: dict) -> None:
    upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    upload(stack, h["admin_b"], {"beta.md": B_DOC})
    sessions = {TENANT_A: ["alpha-1", "shared"], TENANT_B: ["beta-1", "shared"]}
    for tenant, headers in ((TENANT_A, h["member_a"]), (TENANT_B, h["member_b"])):
        for sid in sessions[tenant]:
            chat(stack, headers, sid, "When does the valve open?")

    keys = stack.gateway.portal.call(_all_keys, stack.redis)  # type: ignore[union-attr]
    assert any(k.startswith("rl:") for k in keys)  # rate-limit counters exist, and are the only exception
    data_keys = [k for k in keys if not k.startswith("rl:")]
    assert data_keys
    prefixes = {TENANT_A: f"t:{TENANT_A}:", TENANT_B: f"t:{TENANT_B}:"}
    unprefixed = [k for k in data_keys if not k.startswith(tuple(prefixes.values()))]
    assert unprefixed == []
    for tenant, own in sessions.items():
        other = TENANT_B if tenant == TENANT_A else TENANT_A
        for sid in own:
            mine = [k for k in data_keys if k.startswith(prefixes[tenant]) and k.endswith(f":{sid}")]
            assert mine, f"no keys for {tenant} session {sid}"
        alone = [sid for sid in own if sid != "shared"]
        assert not [k for k in data_keys if k.startswith(prefixes[other]) and k.endswith(tuple(alone))]


def test_i5_the_same_session_id_in_two_tenants_stays_separate(stack: Stack, h: dict) -> None:
    chat(stack, h["member_a"], "shared", "Alpha question about valves?")
    chat(stack, h["member_b"], "shared", "Beta question about pumps?")
    chat(stack, h["member_a"], "alpha-only", "Another alpha question?")

    a_msgs = stack.gateway.get("/api/sessions/shared/messages", headers=h["member_a"]).json()
    b_msgs = stack.gateway.get("/api/sessions/shared/messages", headers=h["member_b"]).json()
    assert [m["content"] for m in a_msgs if m["role"] == "user"] == ["Alpha question about valves?"]
    assert [m["content"] for m in b_msgs if m["role"] == "user"] == ["Beta question about pumps?"]

    assert {s["session_id"] for s in stack.gateway.get("/api/sessions", headers=h["member_b"]).json()} == {
        "shared"
    }
    assert stack.gateway.get("/api/sessions/alpha-only/messages", headers=h["member_b"]).status_code == 404
    assert stack.gateway.delete("/api/sessions/alpha-only", headers=h["member_b"]).status_code == 204
    still = stack.gateway.get("/api/sessions/alpha-only/messages", headers=h["member_a"])
    assert still.status_code == 200 and len(still.json()) == 2  # B's delete only touched B's own keys


# ======================================================================================================
# I6: cached answers are per tenant and are dropped when that tenant's documents change
# ======================================================================================================


def test_i6_no_cache_hit_across_tenants(stack: Stack, h: dict) -> None:
    upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    question = "When does the Zorblax-7 valve open?"

    first = chat(stack, h["member_a"], "a1", question)
    assert first["cached"] is False and first["cited"] == [1]
    again = chat(stack, h["admin_a"], "a2", question)  # another user of tenant A, new session
    assert again["cached"] is True  # control: the answer was cached for tenant A

    other = chat(stack, h["member_b"], "b1", question)
    assert other["cached"] is False
    lookup = stack.retrieval.post("/cache/lookup", json={"question": question}, headers=h["admin_b"]).json()
    assert lookup["hit"] is False
    assert stack.retrieval.post("/cache/lookup", json={"question": question}, headers=h["admin_a"]).json()[
        "hit"
    ]


def test_i6_document_changes_clear_only_that_tenants_cache(stack: Stack, h: dict) -> None:
    (a_job,) = upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    upload(stack, h["admin_b"], {"beta.md": B_DOC})
    chat(stack, h["member_a"], "a1", "When does the Zorblax-7 valve open?")
    chat(stack, h["member_b"], "b1", "When does the pressure valve open?")
    b_cached = cache_count(stack, TENANT_B)
    assert cache_count(stack, TENANT_A) == 1 and b_cached == 1

    extra = (
        "# Seals\n\n## Maintenance\nReplace the pump seals every six months; check the gasket for cracks.\n"
    )
    upload(stack, h["admin_a"], {"extra.md": extra})
    assert cache_count(stack, TENANT_A) == 0  # A's upload dropped A's cache...
    assert cache_count(stack, TENANT_B) == b_cached  # ...and only A's

    chat(stack, h["member_a"], "a2", "When does the Zorblax-7 valve open?")
    assert cache_count(stack, TENANT_A) == 1
    assert (
        stack.ingestion.delete(f"/documents/{a_job['document_id']}", headers=h["admin_a"]).status_code == 204
    )
    assert cache_count(stack, TENANT_A) == 0
    assert cache_count(stack, TENANT_B) == b_cached


# ======================================================================================================
# I10: only admins upload or delete documents, manage users or clear the cache
# ======================================================================================================


def test_i10_member_is_refused_admin_actions_at_the_gateway(stack: Stack, h: dict) -> None:
    some_id = str(uuid.uuid4())
    member = h["member_a"]
    refused = [
        stack.gateway.post(
            "/api/documents", files=[("files", ("x.md", b"# x", "text/markdown"))], headers=member
        ),
        stack.gateway.delete(f"/api/documents/{some_id}", headers=member),
        stack.gateway.get("/api/users", headers=member),
        stack.gateway.post("/api/users", json=GATEWAY_BODIES[("POST", "/api/users")], headers=member),
        stack.gateway.patch(f"/api/users/{some_id}", json={"role": "admin"}, headers=member),
        stack.gateway.delete(f"/api/users/{some_id}", headers=member),
        stack.gateway.delete("/api/cache", headers=member),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused), [r.text for r in refused]
    assert stack.upstream == []  # refused at the edge: nothing reached auth or ingestion

    # controls: a member may still list documents, and an admin passes the same checks
    assert stack.gateway.get("/api/documents", headers=member).status_code == 200
    assert stack.gateway.get("/api/users", headers=h["admin_a"]).status_code == 200
    assert stack.gateway.delete("/api/cache", headers=h["admin_a"]).status_code == 200


def test_i10_member_is_refused_admin_actions_by_the_services(stack: Stack, h: dict) -> None:
    (job,) = upload(stack, h["admin_a"], {"zorblax.md": A_DOC})
    stack.retrieval.post(
        "/cache/store", json=RETRIEVAL_BODIES[("POST", "/cache/store")], headers=h["admin_a"]
    )
    member = h["member_a"]

    resp = stack.ingestion.post(
        "/documents", files=[("files", ("x.md", b"# x", "text/markdown"))], headers=member
    )
    assert resp.status_code == 403
    assert stack.ingestion.delete(f"/documents/{job['document_id']}", headers=member).status_code == 403
    assert stack.retrieval.delete("/cache", headers=member).status_code == 403

    # nothing changed: one document, its chunks, the cached answer
    assert [d["id"] for d in stack.ingestion.get("/documents", headers=member).json()] == [job["document_id"]]
    assert vectorstore.count_doc_points(TENANT_A, job["document_id"]) > 0
    assert cache_count(stack, TENANT_A) == 1
    assert stack.retrieval.delete("/cache", headers=h["admin_a"]).json() == {"deleted": 1}  # control


def test_i10_member_is_refused_user_management_by_auth(auth_api: TestClient) -> None:
    alpha = register(auth_api, "Alpha")
    member = add_member(auth_api, alpha, "Mia")
    body = AUTH_BODIES[("POST", "/users")]
    refused = [
        auth_api.get("/users", headers=member.headers),
        auth_api.post("/users", json=body, headers=member.headers),
        auth_api.patch(f"/users/{member.user_id}", json={"role": "admin"}, headers=member.headers),
        auth_api.patch(f"/users/{alpha.user_id}", json={"role": "member"}, headers=member.headers),
        auth_api.delete(f"/users/{alpha.user_id}", headers=member.headers),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused), [r.text for r in refused]
    users = {u["email"]: u for u in auth_api.get("/users", headers=alpha.headers).json()}
    assert set(users) == {alpha.email, member.email}  # nobody was added
    assert users[member.email]["role"] == "member"  # the member didn't promote themselves
    assert users[alpha.email]["role"] == "admin" and users[alpha.email]["is_active"] is True
