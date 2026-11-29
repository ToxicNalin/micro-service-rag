"""Step 3.2: file parsers (PDF, DOCX, Markdown, TXT)."""

import io

import docx
import pytest

from ingestion_service.parsers import (
    SUPPORTED,
    Section,
    UnsupportedFile,
    extension,
    parse,
    parse_markdown,
)

# ---------- helpers ----------


def make_pdf(pages: list[str]) -> bytes:
    """Build a minimal valid PDF with one line of Helvetica text per page."""
    objects: list[bytes] = []
    n_pages = len(pages)
    font_id = 3 + 2 * n_pages
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n_pages))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    for i, text in enumerate(pages):
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % num + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return out.getvalue()


def make_docx() -> bytes:
    d = docx.Document()
    d.add_paragraph("Preface text before any heading.")
    d.add_heading("Guide", level=1)
    d.add_paragraph("Welcome to the guide.")
    d.add_heading("Install", level=2)
    d.add_paragraph("Run the installer.")
    table = d.add_table(rows=2, cols=3)
    for r, row in enumerate([["Model", "Battery", "Weight"], ["X200", "30 h", "254 g"]]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    d.add_heading("Warranty", level=1)
    d.add_paragraph("Two years.")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


# ---------- dispatch ----------


@pytest.mark.parametrize(
    ("name", "ext"),
    [
        ("a.PDF", "pdf"),
        ("report.final.docx", "docx"),
        ("notes", ""),
        ("dir/x.md", "md"),
        (".hidden", ""),
        ("C:\\docs\\read.me.TXT", "txt"),
    ],
)
def test_extension(name: str, ext: str) -> None:
    assert extension(name) == ext


def test_supported_set() -> None:
    assert {"pdf", "docx", "md", "markdown", "txt"} == SUPPORTED


@pytest.mark.parametrize("name", ["image.png", "archive.zip", "noextension", "legacy.doc"])
def test_unsupported_types_raise(name: str) -> None:
    with pytest.raises(UnsupportedFile):
        parse(name, b"whatever")
    assert issubclass(UnsupportedFile, ValueError)


# ---------- TXT ----------


def test_txt_is_one_section_and_tolerates_bad_bytes() -> None:
    sections = parse("a.txt", "\ufeffHello caf\u00e9 ".encode() + b"\xff\xfe broken")
    assert len(sections) == 1
    s = sections[0]
    assert s.text.startswith("Hello café") and "\ufffd" in s.text and "\ufeff" not in s.text
    assert (s.page, s.heading) == (None, None)


def test_empty_txt_gives_no_sections() -> None:
    assert parse("empty.txt", b"   \n\t ") == []


# ---------- Markdown ----------


def test_markdown_heading_paths() -> None:
    md = (
        "Intro line.\n\n"
        "# Guide\nWelcome.\n\n"
        "## Install\nRun it.\n\n"
        "### Linux\nUse apt.\n\n"
        "## Configure\nEdit the file.\n\n"
        "# FAQ ##\nQuestions.\n"
    )
    got = [(s.heading, s.text) for s in parse_markdown(md)]
    assert got == [
        (None, "Intro line."),
        ("Guide", "Welcome."),
        ("Guide › Install", "Run it."),
        ("Guide › Install › Linux", "Use apt."),
        ("Guide › Configure", "Edit the file."),
        ("FAQ", "Questions."),
    ]


def test_hash_inside_code_fence_is_not_a_heading() -> None:
    md = (
        "# Setup\n"
        "Run this:\n"
        "```bash\n"
        "# install the package\n"
        "pip install docmind\n"
        "```\n"
        "~~~\n# also not a heading\n~~~\n"
        "Done.\n"
    )
    sections = parse_markdown(md)
    assert len(sections) == 1
    assert sections[0].heading == "Setup"
    assert "# install the package" in sections[0].text and "# also not a heading" in sections[0].text


def test_markdown_edge_cases() -> None:
    md = "#NoSpace is text\n    # indented code is text\n#### Deep\nbody\n# \n"
    sections = parse_markdown(md)
    assert sections[0].heading is None and "#NoSpace is text" in sections[0].text
    assert "# indented code is text" in sections[0].text
    assert sections[1].heading == "Deep" and sections[1].text == "body"


def test_heading_titles_keep_inner_hashes() -> None:
    got = [s.heading for s in parse_markdown("# C# basics\ntext\n## F# ##\nmore\n####### seven\n")]
    assert got == ["C# basics", "C# basics › F#"]


def test_heading_without_body_is_dropped() -> None:
    assert [s.heading for s in parse_markdown("# A\n# B\ntext under b\n")] == ["B"]


def test_md_and_markdown_extensions() -> None:
    data = b"# Title\nBody text."
    assert parse("x.md", data) == parse("x.markdown", data) == [Section("Body text.", None, "Title")]


# ---------- DOCX ----------


def test_docx_headings_paragraphs_and_tables() -> None:
    sections = parse("manual.docx", make_docx())
    by_heading = {s.heading: s.text for s in sections}
    assert by_heading[None] == "Preface text before any heading."
    assert by_heading["Guide"] == "Welcome to the guide."
    assert "Run the installer." in by_heading["Guide › Install"]
    assert "Model | Battery | Weight" in by_heading["Guide › Install"]
    assert "X200 | 30 h | 254 g" in by_heading["Guide › Install"]
    assert by_heading["Warranty"] == "Two years."
    assert all(s.page is None for s in sections)


def test_docx_merged_cells_not_repeated() -> None:
    d = docx.Document()
    t = d.add_table(rows=1, cols=3)
    merged = t.cell(0, 0).merge(t.cell(0, 1))
    merged.text = "Wide"
    t.cell(0, 2).text = "Right"
    buf = io.BytesIO()
    d.save(buf)
    assert parse("t.docx", buf.getvalue())[0].text == "Wide | Right"


def test_corrupt_docx_raises_value_error() -> None:
    with pytest.raises(ValueError, match="DOCX"):
        parse("broken.docx", b"this is not a zip file")


# ---------- PDF ----------


def test_pdf_one_section_per_page_with_page_numbers() -> None:
    sections = parse("m.pdf", make_pdf(["First page about batteries.", "", "Third page about warranty."]))
    assert [s.page for s in sections] == [1, 2, 3]
    assert "First page about batteries." in sections[0].text
    assert sections[1].text.strip() == ""
    assert "Third page about warranty." in sections[2].text
    assert all(s.heading is None for s in sections)


def test_corrupt_pdf_raises_value_error() -> None:
    with pytest.raises(ValueError):
        parse("broken.pdf", b"%PDF-1.4 garbage")
