"""Unit tests for self-contained RAG document parsers (PlainText, Markdown, PDF)."""

import io

import pytest

from app.rag.parsers import (
    MarkdownParser,
    PDFParser,
    PlainTextParser,
    UnsupportedDocumentTypeError,
    get_parser,
    sanitize_filename,
)


def test_sanitize_filename_blocks_traversal() -> None:
    assert sanitize_filename("../../etc/passwd.txt") == "passwd.txt"
    assert sanitize_filename(r"C:\Windows\System32\secret.pdf") == "secret.pdf"
    assert sanitize_filename("...hidden\x00file.md") == "hiddenfile.md"
    assert sanitize_filename("") == "document.txt"
    assert len(sanitize_filename("a" * 300 + ".txt")) <= 255


def test_plain_text_parser() -> None:
    parser = PlainTextParser()
    assert ".txt" in parser.supported_extensions
    assert "text/plain" in parser.supported_mime_types

    raw_bytes = b"Hello, World!\x00 This is a test."
    parsed = parser.parse_bytes(raw_bytes, filename="test.txt")

    assert "Hello, World! This is a test." in parsed.content
    assert "\x00" not in parsed.content
    assert parsed.mime_type == "text/plain"
    assert parsed.source == "test.txt"
    assert parsed.metadata["byte_size"] == len(raw_bytes)


def test_markdown_parser_stdlib_headings_skips_fences() -> None:
    parser = MarkdownParser()
    assert ".md" in parser.supported_extensions
    assert "text/markdown" in parser.supported_mime_types

    md_content = (
        "# JakeAI Architecture\n\n"
        "JakeAI is an enterprise platform.\n\n"
        "```python\n"
        "# not a markdown heading\n"
        "def run():\n"
        "    return 1\n"
        "```\n\n"
        "## Core RAG Pipeline\n\n"
        "RAG pipeline uses API embeddings and Qdrant."
    )
    parsed = parser.parse_text(md_content, filename="arch.md")

    assert parsed.metadata.get("headings") == [
        "JakeAI Architecture",
        "Core RAG Pipeline",
    ]
    assert parsed.metadata.get("title") == "JakeAI Architecture"
    assert "enterprise platform" in parsed.content
    assert parsed.mime_type == "text/markdown"


def test_pdf_parser_text_pages_and_magic_header_check() -> None:
    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    pdf_bytes = buf.getvalue()

    parser = PDFParser()
    assert ".pdf" in parser.supported_extensions
    assert "application/pdf" in parser.supported_mime_types

    parsed = parser.parse_bytes(
        pdf_bytes, filename="report.pdf", require_pdf_magic=True
    )
    assert parsed.mime_type == "application/pdf"
    assert parsed.metadata["total_pages"] == 1
    assert "pages" in parsed.metadata

    with pytest.raises(ValueError, match="missing %PDF magic header"):
        parser.parse_bytes(
            b"not a real pdf", filename="fake.pdf", require_pdf_magic=True
        )


def test_get_parser_resolution_and_rejection() -> None:
    assert isinstance(get_parser("doc.txt"), PlainTextParser)
    assert isinstance(get_parser("readme.md"), MarkdownParser)
    assert isinstance(get_parser("statement.pdf"), PDFParser)

    assert isinstance(get_parser(mime_type="text/plain"), PlainTextParser)
    assert isinstance(get_parser(mime_type="text/markdown"), MarkdownParser)
    assert isinstance(get_parser(mime_type="application/pdf"), PDFParser)

    assert isinstance(get_parser("Dividend Notice", is_raw_text=True), PlainTextParser)

    with pytest.raises(UnsupportedDocumentTypeError):
        get_parser("malicious.exe")
    with pytest.raises(UnsupportedDocumentTypeError):
        get_parser("archive.zip")
    with pytest.raises(UnsupportedDocumentTypeError):
        get_parser("photo.png")


@pytest.mark.asyncio
async def test_ingest_file_bytes_markdown_and_pdf(monkeypatch) -> None:
    from app.rag.embedding import TestOnlyFakeEmbeddingProvider
    from app.rag.ingestion import DocumentIngestionPipeline
    from app.rag.retriever import DenseRetriever
    from app.rag.vector_store import QdrantVectorStore

    monkeypatch.setenv("ENVIRONMENT", "test")
    store = QdrantVectorStore(
        embedding_provider=TestOnlyFakeEmbeddingProvider(),
        url="http://127.0.0.1:1",
        allow_memory_fallback=True,
    )
    pipeline = DocumentIngestionPipeline(retriever=DenseRetriever(vector_store=store))

    md_data = b"# Section Header\n\nSome important technical documentation content."
    res = await pipeline.ingest_file_bytes(
        data=md_data,
        filename="guide.md",
        tenant_id="tenant-file-bytes",
        persist_catalog=False,
    )
    assert res.status == "ready"
    assert res.indexed_chunks >= 1
    assert res.tenant_id == "tenant-file-bytes"
    hits = await store.search("important technical", "tenant-file-bytes", top_k=3)
    assert hits and hits[0].source == "guide.md"
