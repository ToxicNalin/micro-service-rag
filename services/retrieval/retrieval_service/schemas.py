"""Pydantic models for search and the semantic cache.

Request models forbid extra fields: no request may carry a tenant, which always comes from the token (I1).
The one exception is InvalidateRequest, used only by the internal, X-Internal-Token-protected endpoint.
"""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

Query = Annotated[str, Field(min_length=1, max_length=2000)]
DocId = Annotated[str, Field(min_length=1, max_length=64)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchRequest(_Request):
    """A hybrid search within the caller's tenant."""

    query: Query
    sub_queries: list[Query] = Field(default_factory=list, max_length=5)
    top_k: int = Field(default=6, ge=1, le=20)
    candidates: int | None = Field(default=None, ge=5, le=200)  # None -> settings.retrieval_candidates
    doc_ids: list[DocId] | None = Field(default=None, max_length=50)
    rerank: bool = True
    expand_neighbors: bool = True
    min_relevance: float | None = Field(default=None, ge=0.0, le=1.0)


class SearchResult(BaseModel):
    """One retrieved chunk."""

    id: str
    doc_id: str
    source: str
    page: int | None
    heading: str | None
    chunk_index: int
    text: str
    context: str  # the chunk plus its neighbours when expand_neighbors is on
    fused_score: float
    relevance: float | None  # reranker score squashed to 0-1; None when rerank is off


class SearchResponse(BaseModel):
    """Search results plus the queries actually run and stage timings (ms)."""

    results: list[SearchResult]
    queries: list[str]
    timings: dict[str, float]


class CacheLookupRequest(_Request):
    """Look up a cached answer for a question within a document scope."""

    question: Query
    doc_ids: list[DocId] | None = Field(default=None, max_length=50)


class CacheLookupResponse(BaseModel):
    """A cache hit (answer + sources) or a miss."""

    hit: bool
    answer: str | None = None
    sources: list[dict[str, Any]] | None = None
    similarity: float | None = None
    cached_question: str | None = None
    created_at: float | None = None


class CacheStoreRequest(_Request):
    """Store an answer for a question within a document scope."""

    question: Query
    doc_ids: list[DocId] | None = Field(default=None, max_length=50)
    answer: str = Field(min_length=1, max_length=50_000)
    sources: list[dict[str, Any]] = Field(max_length=50)
    model: str = Field(min_length=1, max_length=200)


class CacheStoreResponse(BaseModel):
    """ID of the stored cache point."""

    id: str


class InvalidateRequest(_Request):
    """Internal only: the tenant whose cache must be dropped (sent by a trusted service)."""

    tenant_id: str = Field(min_length=1, max_length=64)


class InvalidateResponse(BaseModel):
    """How many cache entries were deleted."""

    deleted: int
