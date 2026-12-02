"""Step 4.1: Reciprocal Rank Fusion, sigmoid and query de-duplication."""

import math
from dataclasses import dataclass

import pytest

from retrieval_service.fusion import dedupe_queries, reciprocal_rank_fusion, sigmoid

# ---------- reciprocal_rank_fusion ----------


def test_single_list_keeps_its_order_and_exact_scores() -> None:
    fused = reciprocal_rank_fusion([["a", "b", "c"]], k=60)
    assert [item for item, _ in fused] == ["a", "b", "c"]
    assert [score for _, score in fused] == pytest.approx([1 / 61, 1 / 62, 1 / 63])


def test_item_in_both_lists_beats_items_in_one() -> None:
    dense = ["d1", "shared", "d3"]
    sparse = ["s1", "shared", "s3"]
    fused = dict(reciprocal_rank_fusion([dense, sparse], k=60))
    assert max(fused, key=fused.get) == "shared"  # type: ignore[arg-type]
    assert fused["shared"] == pytest.approx(2 / 62)
    assert fused["d1"] == fused["s1"] == pytest.approx(1 / 61)


def test_known_example() -> None:
    # A: ranks 1 and 3; B: rank 2 in both; C: rank 3 and 1
    fused = reciprocal_rank_fusion([["A", "B", "C"], ["C", "B", "A"]], k=1)
    scores = dict(fused)
    assert scores["A"] == pytest.approx(1 / 2 + 1 / 4)
    assert scores["B"] == pytest.approx(1 / 3 + 1 / 3)
    assert scores["C"] == pytest.approx(1 / 4 + 1 / 2)
    assert [i for i, _ in fused] == ["A", "C", "B"]  # A and C tie; A was seen first


def test_uses_ranks_not_raw_scores() -> None:
    # the same orderings with wildly different raw scores fuse identically
    @dataclass(frozen=True)
    class Hit:
        id: str
        score: float

    cosine = [Hit("x", 0.91), Hit("y", 0.90)]
    bm25 = [Hit("y", 25.0), Hit("x", 3.0)]
    fused = reciprocal_rank_fusion([cosine, bm25], key=lambda h: h.id)
    assert {h.id for h, _ in fused} == {"x", "y"}
    assert fused[0][1] == pytest.approx(fused[1][1])


def test_key_merges_equal_ids_and_returns_first_seen_object() -> None:
    @dataclass(frozen=True)
    class Point:
        id: str
        source: str

    first = Point("p1", "dense")
    fused = reciprocal_rank_fusion([[first], [Point("p1", "sparse")]], key=lambda p: p.id)
    assert len(fused) == 1 and fused[0][0] is first
    assert fused[0][1] == pytest.approx(2 / 61)


def test_duplicates_within_one_list_count_once() -> None:
    fused = dict(reciprocal_rank_fusion([["a", "a", "b"]], k=60))
    assert fused["a"] == pytest.approx(1 / 61)
    assert fused["b"] == pytest.approx(1 / 63)


def test_empty_inputs() -> None:
    assert reciprocal_rank_fusion([]) == []
    assert reciprocal_rank_fusion([[], []]) == []
    with pytest.raises(ValueError):
        reciprocal_rank_fusion([["a"]], k=-1)


def test_accepts_generators() -> None:
    fused = reciprocal_rank_fusion(iter([iter(["a", "b"]), iter(["b"])]))
    assert [i for i, _ in fused] == ["b", "a"]


# ---------- sigmoid ----------


def test_sigmoid_values() -> None:
    assert sigmoid(0.0) == 0.5
    assert sigmoid(2.0) == pytest.approx(1 / (1 + math.exp(-2)))
    assert sigmoid(-2.0) == pytest.approx(1 - sigmoid(2.0))
    assert 0.99 < sigmoid(8.0) < 1.0


@pytest.mark.parametrize("x", [1000.0, -1000.0, 1e308, -1e308])
def test_sigmoid_never_overflows(x: float) -> None:
    value = sigmoid(x)
    assert 0.0 <= value <= 1.0 and not math.isnan(value)


def test_sigmoid_is_monotonic() -> None:
    xs = [-10, -3, -0.5, 0, 0.5, 3, 10]
    values = [sigmoid(x) for x in xs]
    assert values == sorted(values)


# ---------- dedupe_queries ----------


def test_dedupe_ignores_case_and_whitespace_and_keeps_order() -> None:
    queries = ["Battery life?", "  battery   LIFE? ", "", "   ", "warranty", "Warranty", "pairing"]
    assert dedupe_queries(queries) == ["Battery life?", "warranty", "pairing"]


def test_dedupe_collapses_inner_whitespace() -> None:
    assert dedupe_queries(["how\tlong\n does it  last"]) == ["how long does it last"]


def test_dedupe_limit() -> None:
    queries = [f"q{i}" for i in range(10)]
    assert dedupe_queries(queries) == queries[:5]
    assert dedupe_queries(queries, limit=2) == ["q0", "q1"]
    assert dedupe_queries([]) == []
