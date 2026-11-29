"""Turn uploaded files into Sections of text, keeping page numbers (PDF) and heading paths (DOCX, Markdown).

All functions here are CPU/IO-bound and synchronous: callers run them in a worker thread.
"""

import io
import re
from dataclasses import dataclass

HEADING_SEPARATOR = " › "


@dataclass
class Section:
    """A run of text with where it came from: a PDF page and/or a heading path."""

    text: str
    page: int | None
    heading: str | None


class UnsupportedFile(ValueError):  # noqa: N818 - name fixed by the spec
    """Raised for file types we can't parse."""


SUPPORTED = {"pdf", "docx", "md", "markdown", "txt"}


def extension(filename: str) -> str:
    """Lower-case extension without the dot ("" if none)."""
    name = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." not in name.strip("."):
        return ""
    return name.rsplit(".", 1)[-1].lower()


def parse(filename: str, data: bytes) -> list[Section]:
    """Parse a file by its extension; raise UnsupportedFile for anything not in SUPPORTED."""
    ext = extension(filename)
    if ext == "pdf":
        return parse_pdf(data)
    if ext == "docx":
        return parse_docx(data)
    if ext in ("md", "markdown"):
        return parse_markdown(_decode(data))
    if ext == "txt":
        return parse_txt(data)
    raise UnsupportedFile(f"unsupported file type: .{ext}" if ext else "file has no extension")


def _decode(data: bytes) -> str:
    """UTF-8 (a leading BOM is dropped); invalid bytes become U+FFFD instead of failing."""
    return data.decode("utf-8-sig", errors="replace")


def parse_pdf(data: bytes) -> list[Section]:
    """One section per page, with page = 1-based page number (empty pages give empty text)."""
    from pypdf import PdfReader  # heavy import, only needed for PDFs
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("PDF is password-protected")
        return [
            Section(text=page.extract_text() or "", page=i + 1, heading=None)
            for i, page in enumerate(reader.pages)
        ]
    except PdfReadError as exc:
        raise ValueError(f"could not read PDF: {exc}") from None


class _HeadingPath:
    """Tracks the current heading path, e.g. levels 1 and 2 -> "Guide › Install"."""

    def __init__(self) -> None:
        self._levels: dict[int, str] = {}

    def enter(self, level: int, title: str) -> None:
        """Start a heading at `level`, forgetting any deeper or equal-level headings."""
        self._levels = {k: v for k, v in self._levels.items() if k < level}
        self._levels[level] = title

    @property
    def path(self) -> str | None:
        """The current path joined with ' › ', or None before the first heading."""
        return HEADING_SEPARATOR.join(self._levels[k] for k in sorted(self._levels)) or None


class _SectionBuilder:
    """Collects lines under the current heading and emits a Section whenever the heading changes."""

    def __init__(self) -> None:
        self.sections: list[Section] = []
        self.heading = _HeadingPath()
        self._lines: list[str] = []

    def add(self, line: str) -> None:
        """Add a body line under the current heading."""
        self._lines.append(line)

    def flush(self) -> None:
        """Emit the collected lines as a Section (skipped if they are blank)."""
        text = "\n".join(self._lines).strip()
        if text:
            self.sections.append(Section(text=text, page=None, heading=self.heading.path))
        self._lines = []

    def new_heading(self, level: int, title: str) -> None:
        """Close the current section and continue under a new heading."""
        self.flush()
        self.heading.enter(level, title)


_DOCX_HEADING = re.compile(r"^heading\s+(\d)$", re.I)


def parse_docx(data: bytes) -> list[Section]:
    """Word: a new section at each 'Heading N' paragraph (keeps the heading path); tables as 'a | b' rows."""
    import docx  # python-docx
    from docx.table import Table

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # python-docx raises several unrelated types for corrupt files
        raise ValueError(f"could not read DOCX: {exc}") from None

    out = _SectionBuilder()
    for block in document.iter_inner_content():
        if isinstance(block, Table):
            for row in block.rows:
                cells: list[str] = []
                seen: set[int] = set()
                for cell in row.cells:  # merged cells repeat the same cell object
                    if id(cell._tc) in seen:
                        continue
                    seen.add(id(cell._tc))
                    cells.append(" ".join(cell.text.split()))
                if any(cells):
                    out.add(" | ".join(cells))
            continue
        text = block.text.strip()
        style = block.style.name if block.style is not None else ""
        match = _DOCX_HEADING.match(style or "")
        if match and text:
            out.new_heading(int(match.group(1)), text)
        elif text:
            out.add(text)
    out.flush()
    return out.sections


# CommonMark ATX heading: 1-6 '#', then a space (or end of line); an optional closing '#' run needs a
# space before it, so "# C#" keeps its title "C#" while "# FAQ ##" becomes "FAQ".
_MD_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_MD_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def parse_markdown(text: str) -> list[Section]:
    """Split on #..###### headings (keeping the heading path); '#' lines inside fenced code are text."""
    out = _SectionBuilder()
    fence: str | None = None  # the opening fence while inside a code block
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        fence_match = _MD_FENCE.match(line)
        if fence is not None:
            out.add(line)
            if (
                fence_match
                and fence_match.group(1)[0] == fence[0]
                and len(fence_match.group(1)) >= len(fence)
            ):
                fence = None
            continue
        if fence_match:
            fence = fence_match.group(1)
            out.add(line)
            continue
        heading = _MD_HEADING.match(line)
        if heading:
            title = (heading.group(2) or "").strip()
            if title:  # an empty heading ("#") carries no title: drop the line
                out.new_heading(len(heading.group(1)), title)
        else:
            out.add(line)
    out.flush()
    return out.sections


def parse_txt(data: bytes) -> list[Section]:
    """The whole file as one section (UTF-8, invalid bytes replaced)."""
    text = _decode(data).strip()
    return [Section(text=text, page=None, heading=None)] if text else []
