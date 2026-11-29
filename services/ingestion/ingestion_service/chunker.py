"""Recursive text chunking with overlap, plus contextual headers for embedding."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from ingestion_service.parsers import HEADING_SEPARATOR, Section


@dataclass
class Chunk:
    """One chunk of a document, numbered from 0."""

    index: int
    text: str  # shown to users and expanded as context
    embed_text: str  # "[file › heading]\n" + text, used for embeddings and reranking
    page: int | None
    heading: str | None


SEPARATORS = ["\n\n", "\n", ". ", "? ", "! ", "; ", ", ", " "]

_HYPHEN_BREAK = re.compile(r"(\w)-\n(?=[a-z])")
_SPACES = re.compile(r"[ \t\f\v]+")
_SPACE_AROUND_NEWLINE = re.compile(r" *\n *")
_MANY_NEWLINES = re.compile(r"\n{3,}")


def normalize(text: str) -> str:
    """Normalize line endings and spaces, rejoin words hyphenated across lines, collapse blank runs."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    text = _HYPHEN_BREAK.sub(r"\1", text)
    text = _SPACES.sub(" ", text)
    text = _SPACE_AROUND_NEWLINE.sub("\n", text)
    text = _MANY_NEWLINES.sub("\n\n", text)
    return text.strip()


def split_text(text: str, chunk_size: int = 900, overlap: int = 150) -> list[str]:
    """Split text into chunks of about chunk_size characters, each starting with ~overlap of the last."""
    if chunk_size <= 0 or overlap < 0:
        raise ValueError("chunk_size must be > 0 and overlap >= 0")
    if overlap >= chunk_size:
        raise ValueError("overlap must be smaller than chunk_size")
    text = normalize(text)
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]
    return _merge(_split(text, chunk_size, SEPARATORS), chunk_size, overlap)


def _split(text: str, size: int, seps: list[str]) -> list[str]:
    """Split on the largest separator present (kept at the end of each piece); recurse on big pieces."""
    if len(text) <= size:
        return [text]
    for i, sep in enumerate(seps):
        if sep in text:
            parts = text.split(sep)
            pieces = [p + sep for p in parts[:-1]] + [parts[-1]]
            out: list[str] = []
            for piece in pieces:
                if not piece:
                    continue
                if len(piece) <= size:
                    out.append(piece)
                else:
                    out.extend(_split(piece, size, seps[i + 1 :]))
            return out
    # no separator at all: hard split
    return [text[i : i + size] for i in range(0, len(text), size)]


def _overlap_tail(chunk: str, overlap: int) -> str:
    """The last `overlap` characters of a chunk, starting at a word boundary ("" if none fits)."""
    if overlap <= 0 or not chunk:
        return ""
    if len(chunk) <= overlap:
        return chunk
    tail = chunk[-overlap:]
    if chunk[-overlap - 1].isspace() or tail[0].isspace():
        return tail.lstrip()
    cut = re.search(r"\s", tail)
    return tail[cut.end() :] if cut else ""


def _merge(pieces: list[str], size: int, overlap: int) -> list[str]:
    """Greedily pack pieces up to `size`; each new chunk starts with the previous chunk's overlap tail."""
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > size:
            chunks.append(current.strip())
            tail = _overlap_tail(current.rstrip(), overlap)  # never ends in whitespace
            current = f"{tail} " if tail else ""
        current += piece
    if current.strip():
        chunks.append(current.strip())
    return [c for c in chunks if c]


def build_chunks(
    sections: Iterable[Section],
    title: str,
    chunk_size: int = 900,
    overlap: int = 150,
    min_chars: int = 25,
) -> list[Chunk]:
    """Split every section, drop pieces shorter than min_chars, number from 0, add contextual headers."""
    chunks: list[Chunk] = []
    for section in sections:
        for piece in split_text(section.text, chunk_size, overlap):
            if len(piece) < min_chars:
                continue
            header = f"[{title}{HEADING_SEPARATOR}{section.heading}]" if section.heading else f"[{title}]"
            chunks.append(
                Chunk(
                    index=len(chunks),
                    text=piece,
                    embed_text=f"{header}\n{piece}",
                    page=section.page,
                    heading=section.heading,
                )
            )
    return chunks
