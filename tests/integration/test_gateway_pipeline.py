"""Step 5.6: the chat pipeline, /api/chat (SSE) and /api/ask, with stub LLMs and fake internal services."""

import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from common.security import Principal
from gateway_service import config as gateway_config
from gateway_service import main as gateway_main
from gateway_service import ratelimit
from gateway_service.clients import UpstreamError
from gateway_service.pipeline import should_cache, source_view
from gateway_service.planner import Plan
from gateway_service.prompts import NO_RETRIEVAL_NOTE

WARRANTY_Q = "How long is the X200 warranty?"
ANSWER = "The X200 has a two-year warranty [1]. Batteries are covered for one year [2]."
SMALL_TALK = {"hello", "hi", "thanks!"}


def _result(i: int, text: str) -> dict:
    return {
        "id": f"c{i}",
        "doc_id": f"doc-{i}",
        "source": f"manual-{i}.pdf",
        "page": i,
        "heading": f"Section {i}",
        "chunk_index": i,
        "text": text,
        "context": f"[before] {text} [after]",
        "fused_score": 0.5,
        "relevance": 0.9 - i / 10,
    }


RESULTS = [
    _result(1, "The X200 comes with a two-year limited warranty."),
    _result(2, "Batteries are covered for one year."),
    _result(3, "Warranty claims need the original receipt."),
]


class FakeClients:
    """Stands in for ServiceClients: canned search results and an in-memory semantic cache."""

    def __init__(self) -> None:
        self.cache: dict[tuple, dict] = {}
        self.lookups: list[dict] = []
        self.stores: list[dict] = []
        self.searches: list[dict] = []
        self.search_fails = False
        self.results = list(RESULTS)

    @staticmethod
    def _key(p: Principal, question: str, doc_ids: list[str] | None) -> tuple:
        scope = tuple(sorted(doc_ids)) if doc_ids is not None else None
        return (p.tenant_id, question.strip().lower(), scope)

    async def cache_lookup(self, p: Principal, question: str, doc_ids: list[str] | None) -> dict | None:
        self.lookups.append({"question": question, "doc_ids": doc_ids})
        entry = self.cache.get(self._key(p, question, doc_ids))
        if entry is None:
            return {"hit": False}
        return {"hit": True, "answer": entry["answer"], "sources": entry["sources"], "similarity": 0.98}

    async def cache_store(self, p: Principal, payload: dict) -> None:
        self.stores.append(payload)
        self.cache[self._key(p, payload["question"], payload["doc_ids"])] = payload

    async def search(self, p: Principal, payload: dict) -> dict:
        self.searches.append(payload)
        if self.search_fails:
            raise UpstreamError("retrieval")
        return {"results": self.results, "queries": [payload["query"]], "timings": {}}

    async def request(self, service: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        assert (service, method, path) == ("retrieval", "DELETE", "/cache")
        return httpx.Response(200, json={"deleted": len(self.cache)})

    async def aclose(self) -> None:
        pass


class StubPlanner:
    """No retrieval for small talk; rewrites "and the X300?" from the history; else keeps the question."""

    model = "stub-planner"

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        self.calls += 1
        latest = re.search(r"<latest_message>\n(.*)\n</latest_message>", messages[-1]["content"], re.S)
        message = latest.group(1) if latest else ""
        if message.strip().lower() in SMALL_TALK:
            return json.dumps({"needs_retrieval": False, "standalone_question": message, "sub_queries": []})
        if message == "and the X300?":
            question = "How long is the X300 warranty?"
            return json.dumps({"needs_retrieval": True, "standalone_question": question, "sub_queries": []})
        return json.dumps(
            {"needs_retrieval": True, "standalone_question": message, "sub_queries": ["warranty"]}
        )

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        yield ""


class StubAnswerLLM:
    """Streams a fixed answer word by word (or fails part-way) and records what it was sent."""

    model = "stub-answer-model"

    def __init__(self) -> None:
        self.answer = ANSWER
        self.fail_after: int | None = None
        self.calls: list[list[dict]] = []

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        return self.answer

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        self.calls.append(messages)
        answer = "Hello! How can I help?" if NO_RETRIEVAL_NOTE in messages[-1]["content"] else self.answer
        for i, word in enumerate(answer.split(" ")):
            if self.fail_after is not None and i >= self.fail_after:
                raise RuntimeError("model overloaded")
            yield word if i == 0 else " " + word


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_010.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeClients, StubPlanner, StubAnswerLLM]:
    clients, planner, answer = FakeClients(), StubPlanner(), StubAnswerLLM()
    monkeypatch.setattr(gateway_main, "build_clients", lambda s: clients)
    monkeypatch.setattr(
        gateway_main, "build_llm", lambda s, model: answer if model == s.llm_model else planner
    )
    monkeypatch.setattr(ratelimit, "_now", Clock())
    return clients, planner, answer


@pytest.fixture
def gateway(
    monkeypatch: pytest.MonkeyPatch, fakes: Any, fake_redis: Any, use_local_verifier: Any, tmp_path: Path
) -> Iterator[TestClient]:
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-ui"))
    gateway_config.get_settings.cache_clear()
    monkeypatch.setattr(gateway_main, "build_redis", lambda s: fake_redis)
    with TestClient(gateway_main.create_app()) as client:
        yield client
    gateway_config.get_settings.cache_clear()


@pytest.fixture
def auth(make_token: Callable[..., str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(tenant_id='tenant-a', user_id='user-1')}"}


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def chat(
    client: TestClient, headers: dict[str, str], message: str, session_id: str = "s1", **extra: Any
) -> list:
    resp = client.post(
        "/api/chat", json={"session_id": session_id, "message": message, **extra}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return parse_sse(resp.text)


def stages(events: list[tuple[str, dict]]) -> list[str]:
    return [f"status:{d['stage']}" if t == "status" else t for t, d in events if t != "token"]


def answer_text(events: list[tuple[str, dict]]) -> str:
    return "".join(d["text"] for t, d in events if t == "token")


# ---------- /api/chat ----------


def test_event_order_and_payloads(gateway: TestClient, auth: dict[str, str], fakes: Any) -> None:
    clients, planner, _ = fakes
    resp = gateway.post("/api/chat", json={"session_id": "s1", "message": WARRANTY_Q}, headers=auth)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["Cache-Control"] == "no-cache" and resp.headers["X-Accel-Buffering"] == "no"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"  # security headers on the stream too
    assert resp.text.startswith("event: status\ndata: ")

    events = parse_sse(resp.text)
    assert stages(events) == ["status:planning", "status:retrieving", "sources", "status:generating", "done"]
    types = [t for t, _ in events]
    first_token, last_token = types.index("token"), len(types) - 1 - types[::-1].index("token")
    assert types.index("sources") < first_token and last_token < types.index("done")
    assert answer_text(events) == ANSWER

    retrieving = events[1][1]
    assert retrieving == {"stage": "retrieving", "query": WARRANTY_Q, "sub_queries": ["warranty"]}
    items = next(d for t, d in events if t == "sources")["items"]
    assert [s["n"] for s in items] == [1, 2, 3]
    assert items[0] == {
        "n": 1,
        "doc_id": "doc-1",
        "source": "manual-1.pdf",
        "page": 1,
        "heading": "Section 1",
        "snippet": "The X200 comes with a two-year limited warranty.",
        "relevance": 0.8,
    }  # no full context in the stream

    done = events[-1][1]
    assert done["cited"] == [1, 2] and done["invalid_citations"] == []
    assert done["cached"] is False and done["cache_similarity"] is None
    assert done["rewritten_query"] == WARRANTY_Q and done["session_id"] == "s1"
    assert {"cache_ms", "plan_ms", "retrieve_ms", "first_token_ms", "generate_ms", "total_ms"} <= set(
        done["timings"]
    )

    # searched with the plan; cached under the first-turn question, with full contexts and the model name
    assert clients.searches == [
        {"query": WARRANTY_Q, "sub_queries": ["warranty"], "top_k": 6, "doc_ids": None}
    ]
    (stored,) = clients.stores
    assert (
        stored["question"] == WARRANTY_Q
        and stored["answer"] == ANSWER
        and stored["model"] == "stub-answer-model"
    )
    assert [s["context"] for s in stored["sources"]] == [r["context"] for r in RESULTS]

    # the exchange is saved, with only the cited sources
    saved = gateway.get("/api/sessions/s1/messages", headers=auth).json()
    assert [m["role"] for m in saved] == ["user", "assistant"]
    assert saved[1]["sources"] == [
        {"n": 1, "source": "manual-1.pdf", "page": 1},
        {"n": 2, "source": "manual-2.pdf", "page": 2},
    ]
    assert planner.calls == 1


def test_small_talk_skips_retrieval_and_is_not_cached(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, _, answer_llm = fakes
    events = chat(gateway, auth, "hello")
    assert stages(events) == ["status:planning", "status:generating", "done"]
    assert "sources" not in [t for t, _ in events]
    assert answer_text(events) == "Hello! How can I help?"
    assert events[-1][1]["cited"] == [] and events[-1][1]["cached"] is False
    assert clients.searches == [] and clients.stores == [] and clients.cache == {}
    assert answer_llm.calls[0][-1]["content"].startswith(NO_RETRIEVAL_NOTE)
    assert len(gateway.get("/api/sessions/s1/messages", headers=auth).json()) == 2


def test_same_first_question_in_a_new_session_is_served_from_cache(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, planner, answer_llm = fakes
    chat(gateway, auth, WARRANTY_Q, session_id="s1")
    planner_calls, search_calls, llm_calls = planner.calls, len(clients.searches), len(answer_llm.calls)

    events = chat(gateway, auth, WARRANTY_Q, session_id="s2")
    assert stages(events) == ["status:cache_hit", "sources", "done"]
    assert events[0][1] == {"stage": "cache_hit", "similarity": 0.98}
    tokens = [d for t, d in events if t == "token"]
    assert tokens == [{"text": ANSWER}]  # the whole answer as one token
    items = next(d for t, d in events if t == "sources")["items"]
    assert len(items) == 3 and all("context" not in s for s in items)
    done = events[-1][1]
    assert done["cached"] is True and done["cache_similarity"] == 0.98 and done["cited"] == [1, 2]
    assert done["rewritten_query"] == WARRANTY_Q and "cache_ms" in done["timings"]
    assert "plan_ms" not in done["timings"]
    assert (planner.calls, len(clients.searches), len(answer_llm.calls)) == (
        planner_calls,
        search_calls,
        llm_calls,
    )

    saved = gateway.get("/api/sessions/s2/messages", headers=auth).json()
    assert saved[1]["cached"] is True and [s["n"] for s in saved[1]["sources"]] == [1, 2]


def test_follow_up_uses_the_standalone_question_as_cache_key(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, planner, answer_llm = fakes
    chat(gateway, auth, WARRANTY_Q, session_id="s1")
    events = chat(gateway, auth, "and the X300?", session_id="s1")

    standalone = "How long is the X300 warranty?"
    assert stages(events) == ["status:planning", "status:retrieving", "sources", "status:generating", "done"]
    assert clients.lookups[-1]["question"] == standalone  # looked up after planning, with the rewrite
    assert clients.searches[-1]["query"] == standalone
    assert clients.stores[-1]["question"] == standalone  # and stored under it
    assert events[-1][1]["rewritten_query"] == standalone
    # the LLM saw the earlier exchange, then the new question with fresh sources
    sent = answer_llm.calls[-1]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert sent[0]["content"] == WARRANTY_Q and sent[-1]["content"].endswith(f"Question: {standalone}")

    # asking the rewritten question as a first turn elsewhere now hits the cache
    calls = planner.calls
    hit = chat(gateway, auth, standalone, session_id="s9")
    assert hit[0][1]["stage"] == "cache_hit" and planner.calls == calls

    # a follow-up whose rewrite is already cached is answered from the cache, after planning
    replay = chat(gateway, auth, "and the X300?", session_id="s1")
    assert stages(replay) == ["status:planning", "status:cache_hit", "sources", "done"]
    assert replay[-1][1]["rewritten_query"] == standalone and replay[-1][1]["cached"] is True


def test_invalid_citation_is_reported_and_not_cached(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, _, answer_llm = fakes
    answer_llm.answer = "Two years [1], see also [9]."
    done = chat(gateway, auth, WARRANTY_Q)[-1][1]
    assert done["cited"] == [1] and done["invalid_citations"] == [9]
    assert clients.stores == [] and clients.cache == {}


def test_answer_without_citations_is_not_cached(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, _, answer_llm = fakes
    answer_llm.answer = "The documents don't cover that."
    assert chat(gateway, auth, WARRANTY_Q)[-1][1]["cited"] == []
    assert clients.stores == []


def test_use_cache_false_neither_reads_nor_writes(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, _, _ = fakes
    chat(gateway, auth, WARRANTY_Q, session_id="s1", use_cache=False)
    chat(gateway, auth, WARRANTY_Q, session_id="s2", use_cache=False)
    chat(gateway, auth, "and the X300?", session_id="s1", use_cache=False)
    assert clients.lookups == [] and clients.stores == [] and len(clients.searches) == 3


def test_cache_disabled_in_settings(gateway: TestClient, auth: dict[str, str], fakes: Any) -> None:
    clients, _, _ = fakes
    gateway.app.state.settings.semantic_cache_enabled = False
    chat(gateway, auth, WARRANTY_Q)
    assert clients.lookups == [] and clients.stores == []


def test_doc_ids_and_top_k_reach_search_and_cache(
    gateway: TestClient, auth: dict[str, str], fakes: Any
) -> None:
    clients, _, _ = fakes
    chat(gateway, auth, WARRANTY_Q, doc_ids=["doc-1", "doc-2"], top_k=3)
    assert clients.lookups[0]["doc_ids"] == ["doc-1", "doc-2"]
    assert clients.searches[0]["doc_ids"] == ["doc-1", "doc-2"] and clients.searches[0]["top_k"] == 3
    assert clients.stores[0]["doc_ids"] == ["doc-1", "doc-2"]


def test_search_failure_is_an_error_event(gateway: TestClient, auth: dict[str, str], fakes: Any) -> None:
    clients, _, _ = fakes
    clients.search_fails = True
    events = chat(gateway, auth, WARRANTY_Q)
    assert stages(events) == ["status:planning", "status:retrieving", "error"]
    assert events[-1][1] == {"message": "Search is unavailable", "code": "upstream"}
    assert gateway.get("/api/sessions/s1/messages", headers=auth).status_code == 404  # nothing saved


def test_llm_failure_is_an_error_event(gateway: TestClient, auth: dict[str, str], fakes: Any) -> None:
    clients, _, answer_llm = fakes
    answer_llm.fail_after = 3
    events = chat(gateway, auth, WARRANTY_Q)
    assert [t for t, _ in events][-1] == "error" and "done" not in [t for t, _ in events]
    assert events[-1][1] == {"message": "The language model failed", "code": "llm"}
    assert answer_text(events) == "The X200 has"  # partial text was streamed before the failure
    assert clients.stores == []
    assert gateway.get("/api/sessions/s1/messages", headers=auth).status_code == 404


def test_redis_failure_mid_stream_is_an_error_event(
    gateway: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RedisConnectionError("redis is down")

    monkeypatch.setattr(gateway.app.state.memory, "load", broken)
    events = chat(gateway, auth, WARRANTY_Q)
    assert events == [("error", {"message": "A required service is unavailable", "code": "upstream"})]


@pytest.mark.parametrize(
    "body",
    [
        {"session_id": "bad:id", "message": "q"},
        {"session_id": "s1", "message": ""},
        {"session_id": "s1", "message": "q" * 4001},
        {"session_id": "s1", "message": "q", "top_k": 13},
        {"session_id": "s1", "message": "q", "doc_ids": [f"d{i}" for i in range(51)]},
        {"session_id": "s1", "message": "q", "doc_ids": ["x" * 65]},
        {"session_id": "s1", "message": "q", "tenant_id": "tenant-b"},
    ],
)
def test_chat_request_validation(gateway: TestClient, auth: dict[str, str], fakes: Any, body: dict) -> None:
    clients, planner, _ = fakes
    assert gateway.post("/api/chat", json=body, headers=auth).status_code == 422
    assert gateway.post("/api/ask", json=body, headers=auth).status_code == 422
    assert planner.calls == 0 and clients.lookups == []


def test_chat_needs_a_token(gateway: TestClient) -> None:
    assert gateway.post("/api/chat", json={"session_id": "s1", "message": "q"}).status_code == 401
    assert gateway.post("/api/ask", json={"session_id": "s1", "message": "q"}).status_code == 401


# ---------- /api/ask ----------


def test_ask_returns_answer_sources_and_full_contexts(gateway: TestClient, auth: dict[str, str]) -> None:
    resp = gateway.post("/api/ask", json={"session_id": "s1", "message": WARRANTY_Q}, headers=auth)
    assert resp.status_code == 200
    body = resp.json()
    assert body["answer"] == ANSWER and body["cited"] == [1, 2] and body["invalid_citations"] == []
    assert body["contexts"] == [r["context"] for r in RESULTS]
    assert [s["context"] for s in body["sources"]] == body["contexts"]
    assert body["cached"] is False and body["rewritten_query"] == WARRANTY_Q and body["session_id"] == "s1"

    again = gateway.post("/api/ask", json={"session_id": "s2", "message": WARRANTY_Q}, headers=auth).json()
    assert again["cached"] is True and again["cache_similarity"] == 0.98
    assert again["contexts"] == body["contexts"]  # cached sources keep their full context


def test_ask_small_talk_has_no_sources(gateway: TestClient, auth: dict[str, str]) -> None:
    body = gateway.post("/api/ask", json={"session_id": "s1", "message": "thanks!"}, headers=auth).json()
    assert body["sources"] == [] and body["contexts"] == [] and body["cited"] == []


def test_ask_search_failure_is_502(gateway: TestClient, auth: dict[str, str], fakes: Any) -> None:
    fakes[0].search_fails = True
    resp = gateway.post("/api/ask", json={"session_id": "s1", "message": WARRANTY_Q}, headers=auth)
    assert resp.status_code == 502 and resp.json() == {"detail": "Search is unavailable"}


def test_ask_llm_failure_is_502(gateway: TestClient, auth: dict[str, str], fakes: Any) -> None:
    fakes[2].fail_after = 0
    resp = gateway.post("/api/ask", json={"session_id": "s1", "message": WARRANTY_Q}, headers=auth)
    assert resp.status_code == 502 and resp.json() == {"detail": "The language model failed"}


# ---------- rate limit ----------


def test_request_31_within_a_minute_is_429(gateway: TestClient, auth: dict[str, str]) -> None:
    for i in range(30):
        resp = gateway.post("/api/ask", json={"session_id": f"s{i}", "message": "hello"}, headers=auth)
        assert resp.status_code == 200, (i, resp.text)
    blocked = gateway.post("/api/chat", json={"session_id": "s31", "message": "hello"}, headers=auth)
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "50"


# ---------- admin ----------


def test_clear_cache_is_admin_only(
    gateway: TestClient, auth: dict[str, str], make_token: Callable[..., str], fakes: Any
) -> None:
    chat(gateway, auth, WARRANTY_Q)
    resp = gateway.delete("/api/cache", headers=auth)
    assert resp.status_code == 200 and resp.json() == {"deleted": 1}
    member = {"Authorization": f"Bearer {make_token(user_id='user-2', role='member')}"}
    assert gateway.delete("/api/cache", headers=member).status_code == 403


# ---------- helpers ----------


def test_source_view_and_should_cache() -> None:
    long = {
        "doc_id": "d",
        "source": "a.md",
        "page": None,
        "heading": None,
        "text": "word " * 200,
        "context": "ctx",
    }
    view = source_view(4, long, include_context=False)
    assert (
        view["n"] == 4
        and len(view["snippet"]) <= 400
        and view["snippet"].endswith("…")
        and "context" not in view
    )
    assert source_view(1, long, include_context=True)["context"] == "ctx"

    plan, small_talk = Plan(True, "q", []), Plan(False, "hi", [])
    assert should_cache(plan, RESULTS, [1], [], "answer [1]") is True
    assert should_cache(small_talk, RESULTS, [1], [], "answer [1]") is False
    assert should_cache(plan, [], [1], [], "answer [1]") is False
    assert should_cache(plan, RESULTS, [], [], "answer") is False
    assert should_cache(plan, RESULTS, [1], [9], "answer [1][9]") is False
    assert should_cache(plan, RESULTS, [1], [], "  ") is False
