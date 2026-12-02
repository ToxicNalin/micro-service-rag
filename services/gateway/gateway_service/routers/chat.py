"""POST /api/chat (Server-Sent Events) and POST /api/ask (the same pipeline as one JSON answer)."""

import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from common.security import Principal
from gateway_service.clients import UpstreamError
from gateway_service.pipeline import ChatEvent, PipelineDeps, get_deps, run_chat
from gateway_service.ratelimit import user_rate_limit
from gateway_service.schemas import AskResponse, ChatRequest, SourceView

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def sse_format(event: ChatEvent) -> str:
    """`event: <type>\\ndata: <json>\\n\\n` (json.dumps escapes newlines, so data stays on one line)."""
    return f"event: {event.type}\ndata: {json.dumps(event.data, ensure_ascii=False)}\n\n"


@router.post(
    "/chat",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}, "description": "Server-Sent Events (§7.3)"}},
)
async def chat(
    req: ChatRequest,
    principal: Principal = Depends(user_rate_limit),
    deps: PipelineDeps = Depends(get_deps),
) -> StreamingResponse:
    """Stream status, sources, answer tokens and a final `done` (or an `error`) as Server-Sent Events."""

    async def events() -> AsyncIterator[str]:
        try:
            async for event in run_chat(req, principal, deps):
                yield sse_format(event)
        except (RedisError, UpstreamError) as exc:  # the response has started: report it in the stream
            log.warning("chat stream failed", extra={"error": type(exc).__name__})
            yield sse_format(
                ChatEvent("error", {"message": "A required service is unavailable", "code": "upstream"})
            )
        except Exception:
            log.exception("chat stream crashed")
            yield sse_format(ChatEvent("error", {"message": "Something went wrong", "code": "internal"}))

    return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/ask")
async def ask(
    req: ChatRequest,
    principal: Principal = Depends(user_rate_limit),
    deps: PipelineDeps = Depends(get_deps),
) -> AskResponse:
    """Run the chat pipeline to completion and return one JSON answer, including the full contexts."""
    items: list[dict] = []
    parts: list[str] = []
    done: dict | None = None
    async for event in run_chat(req, principal, deps, include_contexts=True):
        if event.type == "sources":
            items = event.data["items"]
        elif event.type == "token":
            parts.append(event.data["text"])
        elif event.type == "error":
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=event.data["message"])
        elif event.type == "done":
            done = event.data
    if done is None:  # run_chat always ends with done or error; never return a half answer
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="no answer was produced")
    return AskResponse(
        answer="".join(parts),
        sources=[SourceView(**item) for item in items],
        contexts=[item.get("context") or "" for item in items],
        cited=done["cited"],
        invalid_citations=done["invalid_citations"],
        cached=done["cached"],
        cache_similarity=done["cache_similarity"],
        rewritten_query=done["rewritten_query"],
        session_id=done["session_id"],
        timings=done["timings"],
    )
