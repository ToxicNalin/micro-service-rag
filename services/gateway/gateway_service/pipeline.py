"""The chat orchestrator: cache → planner → search → grounded answer → citation check → memory and cache.

`run_chat` follows the pseudo-code in PROJECT_SPEC.md §6.5 step by step (the numbered comments match it).
"""

import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import Request

from common.security import Principal
from gateway_service.citations import cited_indices
from gateway_service.clients import ServiceClients, UpstreamError
from gateway_service.config import Settings
from gateway_service.llm import LLM
from gateway_service.memory import ChatMemory
from gateway_service.planner import Plan, plan_query
from gateway_service.prompts import ANSWER_SYSTEM, build_user_turn
from gateway_service.schemas import ChatRequest

log = logging.getLogger(__name__)

SNIPPET_CHARS = 400
SEARCH_UNAVAILABLE = "Search is unavailable"
LLM_FAILED = "The language model failed"


@dataclass
class ChatEvent:
    """One server-sent event of the chat stream (§7.3)."""

    type: Literal["status", "sources", "token", "done", "error"]
    data: dict


@dataclass
class _Generation:
    """What the answer stream produced: its pieces, and whether the LLM failed."""

    parts: list[str] = field(default_factory=list)
    failed: bool = False

    @property
    def text(self) -> str:
        return "".join(self.parts)


@dataclass
class PipelineDeps:
    """Everything run_chat needs, created once in the app's lifespan."""

    settings: Settings
    clients: ServiceClients
    memory: ChatMemory
    answer_llm: LLM
    planner_llm: LLM


def get_deps(request: Request) -> PipelineDeps:
    """FastAPI dependency: the pipeline's dependencies from `app.state`."""
    state = request.app.state
    return PipelineDeps(state.settings, state.clients, state.memory, state.answer_llm, state.planner_llm)


def _ms(since: float) -> float:
    return round((time.perf_counter() - since) * 1000, 1)


def _snippet(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SNIPPET_CHARS else flat[: SNIPPET_CHARS - 1].rstrip() + "…"


def source_view(n: int, s: dict, include_context: bool) -> dict:
    """A retrieval result as a `SourceView` dict, numbered n; `context` only when include_context."""
    view: dict[str, Any] = {
        "n": n,
        "doc_id": s.get("doc_id", ""),
        "source": s.get("source", ""),
        "page": s.get("page"),
        "heading": s.get("heading"),
        "snippet": _snippet(s.get("text") or s.get("context") or ""),
        "relevance": s.get("relevance"),
    }
    if include_context:
        view["context"] = s.get("context") or s.get("text") or ""
    return view


def _public(view: dict, include_context: bool) -> dict:
    """A view as sent to the browser: the full context is removed unless contexts were requested."""
    return view if include_context else {k: v for k, v in view.items() if k != "context"}


def should_cache(plan: Plan, sources: list[dict], cited: list[int], invalid: list[int], answer: str) -> bool:
    """Cache only grounded answers: retrieval ran, found sources, ≥1 valid citation, no invalid ones."""
    return bool(plan.needs_retrieval and sources and cited and not invalid and answer.strip())


async def replay_cached(hit: dict, *, include_contexts: bool) -> AsyncIterator[ChatEvent]:
    """A cache hit as events: status cache_hit, the stored sources, and the whole answer as one token."""
    yield ChatEvent("status", {"stage": "cache_hit", "similarity": hit.get("similarity")})
    items = [_public(s, include_contexts) for s in hit.get("sources") or []]
    yield ChatEvent("sources", {"items": items})
    yield ChatEvent("token", {"text": hit.get("answer") or ""})


async def run_chat(
    req: ChatRequest, principal: Principal, deps: PipelineDeps, *, include_contexts: bool = False
) -> AsyncIterator[ChatEvent]:
    """Answer one message, yielding §7.3 events. Errors end the stream with an `error` event."""
    t0 = time.perf_counter()
    timings: dict[str, float] = {}
    settings, clients, memory = deps.settings, deps.clients, deps.memory

    def done(**fields: Any) -> ChatEvent:
        timings["total_ms"] = _ms(t0)
        return ChatEvent("done", {**fields, "session_id": req.session_id, "timings": dict(timings)})

    async def serve_hit(hit: dict, rewritten_query: str) -> AsyncIterator[ChatEvent]:
        async for event in replay_cached(hit, include_contexts=include_contexts):
            yield event
        answer, sources = hit.get("answer") or "", hit.get("sources") or []
        cited = cited_indices(answer, len(sources))[0]
        await memory.append_exchange(
            principal, req.session_id, req.message, answer, [sources[n - 1] for n in cited], cached=True
        )
        yield done(
            cited=cited,
            invalid_citations=[],
            cached=True,
            cache_similarity=hit.get("similarity"),
            rewritten_query=rewritten_query,
        )

    async def generate(messages: list[dict], gen: _Generation) -> AsyncIterator[ChatEvent]:
        """Stream the answer as token events into `gen`; an LLM failure ends with an `error` event."""
        t_gen = time.perf_counter()
        try:
            async for piece in deps.answer_llm.stream(ANSWER_SYSTEM, messages, settings.max_answer_tokens):
                if not gen.parts:
                    timings["first_token_ms"] = _ms(t0)  # time to first token, from the request's start
                gen.parts.append(piece)
                yield ChatEvent("token", {"text": piece})
        except Exception as exc:
            log.warning("answer generation failed", extra={"error": type(exc).__name__})
            gen.failed = True
            yield ChatEvent("error", {"message": LLM_FAILED, "code": "llm"})
            return
        timings["generate_ms"] = _ms(t_gen)

    history = await memory.load(principal, req.session_id)
    use_cache = settings.semantic_cache_enabled and req.use_cache
    cache_q = req.message if not history else None

    # 1. first-turn cache check: no planner call needed
    if use_cache and not history:
        t = time.perf_counter()
        hit = await clients.cache_lookup(principal, req.message, req.doc_ids)
        timings["cache_ms"] = _ms(t)
        if hit and hit.get("hit"):
            async for event in serve_hit(hit, req.message):
                yield event
            return

    # 2. plan
    yield ChatEvent("status", {"stage": "planning"})
    t = time.perf_counter()
    plan = await plan_query(deps.planner_llm, req.message, history, enabled=settings.query_planner)
    timings["plan_ms"] = _ms(t)

    # 3. small talk: answer without retrieval, never cached
    if not plan.needs_retrieval:
        yield ChatEvent("status", {"stage": "generating"})
        messages = ChatMemory.as_llm_messages(history) + [
            {"role": "user", "content": build_user_turn(req.message, None, False)}
        ]
        gen = _Generation()
        async for event in generate(messages, gen):
            yield event
        if gen.failed:
            return
        await memory.append_exchange(principal, req.session_id, req.message, gen.text, [], cached=False)
        yield done(
            cited=[],
            invalid_citations=[],
            cached=False,
            cache_similarity=None,
            rewritten_query=plan.standalone_question,
        )
        return

    # 4. follow-up cache check, using the rewritten question
    if history:
        cache_q = plan.standalone_question
        if use_cache:
            t = time.perf_counter()
            hit = await clients.cache_lookup(principal, cache_q, req.doc_ids)
            timings["cache_ms"] = _ms(t)
            if hit and hit.get("hit"):
                async for event in serve_hit(hit, cache_q):
                    yield event
                return

    # 5. retrieve
    yield ChatEvent(
        "status", {"stage": "retrieving", "query": plan.standalone_question, "sub_queries": plan.sub_queries}
    )
    t = time.perf_counter()
    try:
        result = await clients.search(
            principal,
            {
                "query": plan.standalone_question,
                "sub_queries": plan.sub_queries,
                "top_k": req.top_k,
                "doc_ids": req.doc_ids,
            },
        )
    except UpstreamError:
        yield ChatEvent("error", {"message": SEARCH_UNAVAILABLE, "code": "upstream"})
        return
    timings["retrieve_ms"] = _ms(t)
    sources: list[dict] = result.get("results") or []
    views = [source_view(i, s, include_context=True) for i, s in enumerate(sources, 1)]
    yield ChatEvent("sources", {"items": [_public(v, include_contexts) for v in views]})

    # 6. generate
    yield ChatEvent("status", {"stage": "generating"})
    messages = ChatMemory.as_llm_messages(history) + [
        {"role": "user", "content": build_user_turn(plan.standalone_question, sources, True)}
    ]
    gen = _Generation()
    async for event in generate(messages, gen):
        yield event
    if gen.failed:
        return

    # 7. validate, save, cache
    answer = gen.text
    cited, invalid = cited_indices(answer, len(sources))
    await memory.append_exchange(
        principal, req.session_id, req.message, answer, [views[n - 1] for n in cited], cached=False
    )
    if use_cache and should_cache(plan, sources, cited, invalid, answer):
        await clients.cache_store(
            principal,
            {
                "question": cache_q,
                "doc_ids": req.doc_ids,
                "answer": answer,
                "sources": views,
                "model": deps.answer_llm.model,
            },
        )
    yield done(
        cited=cited,
        invalid_citations=invalid,
        cached=False,
        cache_similarity=None,
        rewritten_query=plan.standalone_question,
    )
