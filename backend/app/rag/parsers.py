"""Self-contained document parsers for plain text, Markdown, and PDF formats."""

from __future__ import annotations

import base64
import contextlib
import io
import logging
import mimetypes
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.rag.normalizer import normalize_text

logger = logging.getLogger(__name__)

ALLOWED_UPLOAD_EXTENSIONS: frozenset[str] = frozenset({".txt", ".md", ".pdf"})
MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024  # 10 MB

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_filename(filename: str | None, default: str = "document.txt") -> str:
    """Strip path separators, traversal sequences, and control chars from filenames."""
    if not filename:
        return default
    # Normalize Windows and POSIX separators, keep only the final segment.
    cleaned = filename.replace("\\", "/").split("/")[-1]
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned).strip()
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "")
    cleaned = cleaned.lstrip(". ")
    if not cleaned:
        return default
    if len(cleaned) > 255:
        stem = Path(cleaned).stem[:240]
        suffix = Path(cleaned).suffix[:15]
        cleaned = f"{stem}{suffix}" or default
    return cleaned


class UnsupportedDocumentTypeError(ValueError):
    """Raised when a file format or MIME type is not supported by the ingestion pipeline."""


class ParsedDocument(BaseModel):
    """Normalized output from a document parser containing extracted text and metadata."""

    content: str = Field(..., description="Normalized extracted document text")
    source: str = Field(..., description="Original filename, URI, or title")
    mime_type: str = Field(..., description="Validated MIME type")
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Extracted structural document metadata"
    )


class BaseDocumentParser(ABC):
    """Abstract base contract for document format parsers."""

    @property
    @abstractmethod
    def supported_mime_types(self) -> set[str]:
        """Set of supported MIME types."""

    @property
    @abstractmethod
    def supported_extensions(self) -> set[str]:
        """Set of supported file extensions (including leading dot)."""

    @abstractmethod
    def parse_bytes(
        self,
        data: bytes,
        filename: str = "document",
        metadata: dict[str, Any] | None = None,
    ) -> ParsedDocument:
        """Parse raw binary data into a ParsedDocument."""

    def parse_text(
        self,
        text: str,
        filename: str = "document",
        metadata: dict[str, Any] | None = None,
    ) -> ParsedDocument:
        """Parse raw text into a ParsedDocument."""
        return self.parse_bytes(
            data=text.encode("utf-8"),
            filename=filename,
            metadata=metadata,
        )


class PlainTextParser(BaseDocumentParser):
    """Parser for raw plain text documents (.txt, text/plain)."""

    @property
    def supported_mime_types(self) -> set[str]:
        return {"text/plain", "text/csv", "application/json"}

    @property
    def supported_extensions(self) -> set[str]:
        return {".txt", ".text", ".log", ".csv", ".json"}

    def parse_bytes(
        self,
        data: bytes,
        filename: str = "document.txt",
        metadata: dict[str, Any] | None = None,
    ) -> ParsedDocument:
        meta = metadata.copy() if metadata else {}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1", errors="replace")

        normalized = normalize_text(text)
        meta["byte_size"] = len(data)
        meta["char_count"] = len(normalized)

        return ParsedDocument(
            content=normalized,
            source=filename,
            mime_type="text/plain",
            metadata=meta,
        )


def _extract_markdown_headings(text: str) -> list[str]:
    """Extract ATX Markdown headings using stdlib only, skipping fenced code blocks."""
    headings: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in text.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            continue
        if in_fence:
            continue
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            heading_text = heading_match.group(1).strip()
            if heading_text:
                headings.append(heading_text)
    return headings


class MarkdownParser(BaseDocumentParser):
    """Structure-aware Markdown parser using stdlib only (no optional deps)."""

    @property
    def supported_mime_types(self) -> set[str]:
        return {"text/markdown", "text/x-markdown"}

    @property
    def supported_extensions(self) -> set[str]:
        return {".md", ".markdown"}

    def parse_bytes(
        self,
        data: bytes,
        filename: str = "document.md",
        metadata: dict[str, Any] | None = None,
    ) -> ParsedDocument:
        meta = metadata.copy() if metadata else {}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1", errors="replace")

        headings = _extract_markdown_headings(text)
        normalized = normalize_text(text)
        meta["byte_size"] = len(data)
        meta["char_count"] = len(normalized)
        if headings:
            meta["headings"] = headings
            if "title" not in meta:
                meta["title"] = headings[0]

        return ParsedDocument(
            content=normalized,
            source=filename,
            mime_type="text/markdown",
            metadata=meta,
        )


class PDFParser(BaseDocumentParser):
    """Page-aware PDF parser extracting text and page metadata using pypdf."""

    @property
    def supported_mime_types(self) -> set[str]:
        return {"application/pdf", "application/x-pdf"}

    @property
    def supported_extensions(self) -> set[str]:
        return {".pdf"}

    def parse_bytes(
        self,
        data: bytes,
        filename: str = "document.pdf",
        metadata: dict[str, Any] | None = None,
        *,
        require_pdf_magic: bool = False,
    ) -> ParsedDocument:
        meta = metadata.copy() if metadata else {}
        if not data.startswith(b"%PDF"):
            if require_pdf_magic:
                raise ValueError(
                    f"Invalid PDF file '{filename}': missing %PDF magic header."
                )
            with contextlib.suppress(Exception):
                decoded = base64.b64decode(data, validate=True)
                if decoded.startswith(b"%PDF"):
                    data = decoded

        if not data.startswith(b"%PDF"):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("latin-1", errors="replace")
            normalized = normalize_text(text)
            meta["byte_size"] = len(data)
            meta["char_count"] = len(normalized)
            meta["format_note"] = "pre-extracted text"
            return ParsedDocument(
                content=normalized,
                source=filename,
                mime_type="application/pdf",
                metadata=meta,
            )

        try:
            import pypdf

            reader = pypdf.PdfReader(io.BytesIO(data))
            page_texts: list[str] = []
            pages_metadata: list[dict[str, Any]] = []

            for page_idx, page in enumerate(reader.pages, start=1):
                raw_text = page.extract_text() or ""
                norm_text = normalize_text(raw_text)
                if norm_text:
                    page_texts.append(f"[Page {page_idx}]\n{norm_text}")
                    pages_metadata.append(
                        {"page_number": page_idx, "char_count": len(norm_text)}
                    )

            full_content = "\n\n".join(page_texts)
            meta["byte_size"] = len(data)
            meta["total_pages"] = len(reader.pages)
            meta["extracted_pages"] = len(pages_metadata)
            meta["pages"] = pages_metadata

            return ParsedDocument(
                content=full_content,
                source=filename,
                mime_type="application/pdf",
                metadata=meta,
            )
        except Exception as exc:
            raise ValueError(f"Failed to read PDF file '{filename}': {exc}") from exc


_PARSERS: list[BaseDocumentParser] = [
    PDFParser(),
    MarkdownParser(),
    PlainTextParser(),
]


def get_parser(
    filename: str = "document.txt",
    mime_type: str | None = None,
    is_raw_text: bool = False,
) -> BaseDocumentParser:
    """Resolve parser by file extension and MIME type, or raise UnsupportedDocumentTypeError."""
    ext = Path(filename).suffix.lower()
    guessed_mime = mime_type or mimetypes.guess_type(filename)[0]

    for parser in _PARSERS:
        if ext and ext in parser.supported_extensions:
            return parser
        if guessed_mime and guessed_mime in parser.supported_mime_types:
            return parser

    unsupported_binary_extensions = {
        ".exe",
        ".bin",
        ".tar",
        ".gz",
        ".zip",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".mp4",
        ".mp3",
        ".dll",
        ".so",
        ".dylib",
        ".iso",
        ".7z",
    }
    if is_raw_text and (not ext or ext not in unsupported_binary_extensions):
        return PlainTextParser()

    raise UnsupportedDocumentTypeError(
        f"Unsupported document format for file '{filename}' with MIME type '{guessed_mime}'. "
        f"Supported extensions: {', '.join(sorted({e for p in _PARSERS for e in p.supported_extensions}))}"
    )
