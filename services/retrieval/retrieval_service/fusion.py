"""Pure ranking helpers: Reciprocal Rank Fusion, sigmoid, query de-duplication."""

import math
from collections.abc import Callable, Hashable, Iterable
from typing import Any


def reciprocal_rank_fusion[T](
    ranked_lists: Iterable[Iterable[T]],
    key: Callable[[T], Hashable] = lambda x: x,
    k: int = 60,
) -> list[tuple[T, float]]:
    """Fuse ranked lists: each item scores sum(1 / (k + rank)) over the lists it appears in; best first.

    Ranks start at 1 and only ranks are used, so lists with incomparable scores (dense cosine vs BM25)
    can be mixed safely. An item repeated within one list counts once, at its best rank. Ties keep the
    order in which items were first seen.
    """
    if k < 0:
        raise ValueError("k must be >= 0")
    scores: dict[Hashable, float] = {}
    first: dict[Hashable, T] = {}
    for ranked in ranked_lists:
        seen: set[Hashable] = set()
        for rank, item in enumerate(ranked, start=1):
            ident = key(item)
            if ident in seen:
                continue
            seen.add(ident)
            if ident not in first:
                first[ident] = item
            scores[ident] = scores.get(ident, 0.0) + 1.0 / (k + rank)
    # sorted() is stable, so tied items keep the order in which they were first seen
    order = sorted(scores, key=lambda ident: scores[ident], reverse=True)
    return [(first[ident], scores[ident]) for ident in order]


def sigmoid(x: float) -> float:
    """Squash a reranker logit to 0-1 (numerically stable for large |x|)."""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def _normalize_query(q: Any) -> str:
    return " ".join(str(q).split())


def dedupe_queries(queries: Iterable[str], limit: int = 5) -> list[str]:
    """Drop empty and duplicate queries (ignoring case and whitespace), keep order, return at most `limit`."""
    out: list[str] = []
    seen: set[str] = set()
    for q in queries:
        cleaned = _normalize_query(q) if q is not None else ""
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        out.append(cleaned)
        if len(out) >= limit:
            break
    return out
