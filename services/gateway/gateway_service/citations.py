"""Citation checks: which `[n]` markers in an answer point at real sources."""

import re

# [3] and also [1, 3] (models sometimes group citations even when asked for [1][3])
_CITATION = re.compile(r"\[(\d{1,4}(?:\s*,\s*\d{1,4})*)\]")


def cited_indices(answer: str, n_sources: int) -> tuple[list[int], list[int]]:
    """Every [n] in the answer: (valid numbers 1..n_sources, invalid numbers), both sorted and unique."""
    numbers = {int(part) for group in _CITATION.findall(answer or "") for part in group.split(",")}
    valid = sorted(n for n in numbers if 1 <= n <= n_sources)
    invalid = sorted(n for n in numbers if not 1 <= n <= n_sources)
    return valid, invalid
