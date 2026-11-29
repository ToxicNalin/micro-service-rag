"""Step 3.2: normalization, recursive splitting with overlap, and chunk building."""

import pytest

from ingestion_service.chunker import Chunk, build_chunks, normalize, split_text
from ingestion_service.parsers import Section


def _paragraphs(n: int = 30) -> list[str]:
    return [
        f"Paragraph {i} explains feature number {i} of the X200 headphones in a few plain sentences. "
        f"It mentions battery, pairing and warranty details so the text looks realistic. End {i}."
        for i in range(n)
    ]


# ---------- normalize ----------


def test_normalize_line_endings_spaces_and_blank_runs() -> None:
    raw = "Hello  \t world\r\nnext line\r\rafter\n\n\n\n\nfar   below  "
    assert normalize(raw) == "Hello world\nnext line\n\nafter\n\nfar below"


def test_normalize_rejoins_hyphenated_words() -> None:
    assert normalize("The head-\nphones are wire-\nless.") == "The headphones are wireless."


def test_normalize_keeps_real_hyphens() -> None:
    # a hyphen before an upper-case word or a number at a line break is a real hyphen
    assert normalize("Model X-\nRay and pre-\n2020") == "Model X-\nRay and pre-\n2020"
    assert normalize("well-known fact") == "well-known fact"


# ---------- split_text ----------


def test_short_text_gives_one_chunk() -> None:
    assert split_text("Just a short note.", 900, 150) == ["Just a short note."]


@pytest.mark.parametrize("text", ["", "   ", "\n\n\t"])
def test_empty_text_gives_no_chunks(text: str) -> None:
    assert split_text(text) == []


@pytest.mark.parametrize(("size", "overlap"), [(100, 100), (100, 150), (0, 0), (100, -1)])
def test_bad_sizes_raise(size: int, overlap: int) -> None:
    with pytest.raises(ValueError):
        split_text("text", size, overlap)


@pytest.mark.parametrize(("size", "overlap"), [(900, 150), (300, 50), (120, 30)])
def test_chunks_respect_size_limit(size: int, overlap: int) -> None:
    chunks = split_text("\n\n".join(_paragraphs()), size, overlap)
    assert len(chunks) > 1
    assert all(len(c) <= size + overlap for c in chunks), max(len(c) for c in chunks)


def test_every_paragraph_appears_in_some_chunk() -> None:
    paragraphs = _paragraphs()
    chunks = split_text("\n\n".join(paragraphs), 400, 80)
    for p in paragraphs:
        assert any(p in c for c in chunks), p[:40]


def test_consecutive_chunks_overlap() -> None:
    chunks = split_text("\n\n".join(_paragraphs()), 300, 60)
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        # the start of each chunk repeats some words from the end of the previous one
        head = nxt.split()[0:3]
        assert " ".join(head) in prev, (prev[-80:], nxt[:80])


def test_overlap_starts_at_word_boundary() -> None:
    words = " ".join(f"word{i:03d}" for i in range(200))
    chunks = split_text(words, 100, 30)
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        first_word = nxt.split()[0]
        assert first_word in prev.split(), f"{first_word!r} is a cut-off word"


def test_unbreakable_text_is_hard_split() -> None:
    blob = "x" * 2500
    chunks = split_text(blob, 900, 150)
    assert len(chunks) == 3
    assert "".join(chunks) == blob  # nothing lost (no word boundary, so no overlap is added)
    assert all(len(c) <= 900 for c in chunks)


def test_long_sentence_splits_on_smaller_separators() -> None:
    text = ", ".join(f"item {i}" for i in range(300))  # one line, commas only
    chunks = split_text(text, 200, 40)
    assert all(len(c) <= 240 for c in chunks)
    assert "item 0" in chunks[0] and "item 299" in chunks[-1]


# ---------- build_chunks ----------


def test_build_chunks_numbers_and_headers() -> None:
    sections = [
        Section("Intro text that is long enough to keep around.", page=1, heading=None),
        Section(
            "Install steps: run the installer and follow the prompts.", page=2, heading="Guide › Install"
        ),
    ]
    chunks = build_chunks(sections, "manual.pdf", 900, 150)
    assert [c.index for c in chunks] == [0, 1]
    assert chunks[0].embed_text == "[manual.pdf]\nIntro text that is long enough to keep around."
    assert chunks[1].embed_text.startswith("[manual.pdf › Guide › Install]\n")
    assert chunks[1].embed_text.endswith(chunks[1].text)
    assert (chunks[1].page, chunks[1].heading) == (2, "Guide › Install")
    assert isinstance(chunks[0], Chunk)


def test_build_chunks_drops_tiny_pieces_and_keeps_numbering_dense() -> None:
    sections = [
        Section("ok", page=1, heading=None),  # under min_chars
        Section("This section is comfortably longer than the minimum.", page=2, heading=None),
        Section("", page=3, heading=None),
        Section("Another section that is long enough to be kept.", page=4, heading="H"),
    ]
    chunks = build_chunks(sections, "f.pdf", 900, 150, min_chars=25)
    assert [(c.index, c.page) for c in chunks] == [(0, 2), (1, 4)]


def test_build_chunks_multi_chunk_section_keeps_metadata() -> None:
    section = Section("\n\n".join(_paragraphs(10)), page=7, heading="Specs")
    chunks = build_chunks([section], "x.md", 300, 50)
    assert len(chunks) > 2
    assert all(c.page == 7 and c.heading == "Specs" for c in chunks)
    assert [c.index for c in chunks] == list(range(len(chunks)))


def test_build_chunks_of_nothing() -> None:
    assert build_chunks([], "x.txt") == []
    assert build_chunks([Section("   ", None, None)], "x.txt") == []
