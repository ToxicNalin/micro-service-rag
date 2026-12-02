"""The caller's chat sessions. ChatMemory builds every key from the token, so nobody sees another user's."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status

from common.security import Principal, get_principal
from gateway_service.memory import SESSION_ID_PATTERN, ChatMemory
from gateway_service.schemas import SessionOut

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

SessionId = Annotated[str, Path(pattern=SESSION_ID_PATTERN, description="1-64 of A-Z a-z 0-9 _ -")]


def _memory(request: Request) -> ChatMemory:
    return request.app.state.memory


@router.get("")
async def list_sessions(request: Request, principal: Principal = Depends(get_principal)) -> list[SessionOut]:
    """The caller's sessions, newest first: `[{session_id, title, updated_at}]` (times are unix seconds)."""
    return [SessionOut(**item) for item in await _memory(request).list_sessions(principal)]


@router.get("/{session_id}/messages")
async def get_session_messages(
    session_id: SessionId, request: Request, principal: Principal = Depends(get_principal)
) -> list[dict[str, Any]]:
    """All stored messages of one of the caller's sessions: `[{role, content, ts, sources?, cached?}]`."""
    messages = await _memory(request).get_messages(principal, session_id)
    if messages is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="session not found")
    return messages


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_id: SessionId, request: Request, principal: Principal = Depends(get_principal)
) -> Response:
    """Delete one of the caller's sessions (204 even if it was already gone)."""
    await _memory(request).delete_session(principal, session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
