"""Request and response models for chat, ask and sessions."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from gateway_service.memory import SESSION_ID_PATTERN

DocId = Annotated[str, Field(min_length=1, max_length=64)]  # same limit as retrieval's /search


class ChatRequest(BaseModel):
    """One user message in a session. Extra fields are refused, so no request can carry a tenant (I1)."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(pattern=SESSION_ID_PATTERN, examples=["a1b2c3"])
    message: str = Field(min_length=1, max_length=4000, examples=["How long is the warranty?"])
    doc_ids: list[DocId] | None = Field(default=None, max_length=50)
    top_k: int = Field(default=6, ge=1, le=12)
    use_cache: bool = True


class SourceView(BaseModel):
    """A numbered source as the browser sees it; `context` only when contexts are requested (/api/ask)."""

    n: int
    doc_id: str
    source: str
    page: int | None = None
    heading: str | None = None
    snippet: str = Field(max_length=400)
    relevance: float | None = None
    context: str | None = None


class AskResponse(BaseModel):
    """The whole result of /api/ask (the JSON twin of the /api/chat stream)."""

    answer: str
    sources: list[SourceView]
    contexts: list[str]
    cited: list[int]
    invalid_citations: list[int]
    cached: bool
    cache_similarity: float | None
    rewritten_query: str
    session_id: str
    timings: dict[str, float]


class SessionOut(BaseModel):
    """One of the caller's sessions (`updated_at` is unix seconds)."""

    session_id: str
    title: str
    updated_at: float
