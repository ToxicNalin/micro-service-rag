"""Step 4.3: semantic-cache keys - question normalization, the numbers guard, scope keys, point IDs."""

import re
from uuid import UUID

import pytest

from retrieval_service.cache import cache_point_id, digit_tokens, normalize_question, scope_key


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  How   LONG is the Warranty??  ", "how long is the warranty"),
        ("How long is the warranty.", "how long is the warranty"),
        ("Really?!", "really"),
        ("Tabs\tand\nnewlines", "tabs and newlines"),
        ("ＸＲ２００ battery", "xr200 battery"),  # full-width characters (NFKC)
        ("Is it v1.2?", "is it v1.2"),
        ("Price: $5, right?", "price: $5, right"),
        ("...?", ""),
    ],
)
def test_normalize_question(raw: str, expected: str) -> None:
    assert normalize_question(raw) == expected


def test_normalization_makes_trivial_variants_equal() -> None:
    variants = ["How long is the warranty?", "how long is the warranty", "  HOW long is the   warranty?! "]
    assert len({normalize_question(v) for v in variants}) == 1


@pytest.mark.parametrize(
    ("question", "tokens"),
    [
        ("Battery life of the X200?", ["x200"]),
        ("X200 vs X300 in 2023, firmware v1.2.", ["2023", "v1.2", "x200", "x300"]),
        ("x200 X200 x200", ["x200"]),
        ("How long is the warranty?", []),
        ("A 30-hour battery", ["30"]),
    ],
)
def test_digit_tokens(question: str, tokens: list[str]) -> None:
    assert digit_tokens(question) == tokens


def test_numbers_guard_distinguishes_models() -> None:
    assert digit_tokens("battery of X200") != digit_tokens("battery of X300")
    assert digit_tokens("Battery of the X200?") == digit_tokens("the x200 battery")


def test_scope_key() -> None:
    assert scope_key(None) == "all"
    key = scope_key(["doc-b", "doc-a"])
    assert re.fullmatch(r"[0-9a-f]{16}", key)
    assert key == scope_key(["doc-a", "doc-b", "doc-a"])  # order and duplicates don't matter
    assert key != scope_key(["doc-a"])
    assert scope_key([]) != "all"  # an empty selection is not "all documents"


def test_cache_point_id() -> None:
    pid = cache_point_id("tenant-a", "all", "how long is the warranty")
    assert UUID(pid).version == 5
    assert pid == cache_point_id("tenant-a", "all", "how long is the warranty")
    assert pid != cache_point_id("tenant-b", "all", "how long is the warranty")
    assert pid != cache_point_id("tenant-a", scope_key(["d1"]), "how long is the warranty")
    assert pid != cache_point_id("tenant-a", "all", "how long is the battery")
