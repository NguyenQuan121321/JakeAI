"""RAG Document Ingestion Pipeline with dual-write SQL catalog state machine."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.rag.models import DocumentChunk
from app.rag.normalizer import normalize_text
from app.rag.parsers import PDFParser, get_parser, sanitize_filename
from app.rag.retriever import DenseRetriever, default_dense_retriever

logger = logging.getLogger(__name__)


class RecursiveCharacterTextSplitter:
    """Lightweight pure-Python recursive text splitter with sliding overlap."""

    def __init__(
        self,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        separators: list[str] | None = None,
    ) -> None:
        self.chunk_size = max(1, chunk_size)
        self.chunk_overlap = max(0, min(chunk_overlap, self.chunk_size - 1))
        self.separators = separators or ["\n\n", "\n", ". ", "; ", ", ", " ", ""]

    def _split_recursive(self, text: str, separators: list[str]) -> list[str]:
        if len(text) <= self.chunk_size or not separators:
            return [text] if text else []
        sep = separators[0]
        rest = separators[1:]
        if sep == "":
            step = max(1, self.chunk_size - self.chunk_overlap)
            return [text[i : i + self.chunk_size] for i in range(0, len(text), step)]
        parts = text.split(sep)
        if len(parts) == 1:
            return self._split_recursive(text, rest)
        pieces: list[str] = []
        current = ""
        for part in parts:
            candidate = part if not current else f"{current}{sep}{part}"
            if len(candidate) <= self.chunk_size:
                current = candidate
            else:
                if current:
                    pieces.append(current)
                if len(part) > self.chunk_size:
                    pieces.extend(self._split_recursive(part, rest))
                    current = ""
                else:
                    current = part
        if current:
            pieces.append(current)
        return pieces

    def split_text(self, text: str) -> list[str]:
        """Split text into non-empty chunks bounded by chunk_size with overlap."""
        cleaned = text.strip()
        if not cleaned:
            return []
        raw = [
            p.strip()
            for p in self._split_recursive(cleaned, self.separators)
            if p.strip()
        ]
        if self.chunk_overlap <= 0 or len(raw) <= 1:
            return raw
        merged: list[str] = [raw[0]]
        for piece in raw[1:]:
            prev = merged[-1]
            tail = (
                prev[-self.chunk_overlap :] if len(prev) > self.chunk_overlap else prev
            )
            if (
                tail
                and not piece.startswith(tail)
                and len(tail) + 1 + len(piece) <= self.chunk_size
            ):
                merged.append(f"{tail} {piece}".strip())
            else:
                merged.append(piece)
        return merged


class DocumentIngestRequest(BaseModel):
    """Payload for ingesting raw document text into tenant-isolated RAG storage."""

    content: str = Field(
        default="",
        description="Raw document text to be chunked and indexed",
    )
    text: str | None = Field(
        default=None,
        description="Alias for content",
    )
    source: str = Field(
        default="Internal Document",
        description="Source document name, title, or identifier",
    )
    title: str | None = Field(
        default=None,
        description="Optional alias for source",
    )
    filename: str | None = Field(
        default=None,
        description="Optional alias for source",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary metadata attached to each document chunk",
    )
    chunk_size: int = Field(
        default=500,
        ge=50,
        le=4000,
        description="Maximum characters per document chunk",
    )
    chunk_overlap: int = Field(
        default=50,
        ge=0,
        le=1000,
        description="Character overlap between consecutive chunks",
    )

    @model_validator(mode="before")
    @classmethod
    def harmonize_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("content") and data.get("text"):
                data["content"] = data["text"]
            elif not data.get("text") and data.get("content"):
                data["text"] = data["content"]
            if not data.get("source") or data.get("source") == "Internal Document":
                alias = data.get("filename") or data.get("title")
                if alias:
                    data["source"] = str(alias)
        return data


class DocumentIngestResponse(BaseModel):
    """Outcome metadata of document ingestion including SQL catalog fields."""

    id: str = Field(description="RAG document catalog UUID")
    filename: str = Field(description="Sanitized document filename or source title")
    content_type: str = Field(default="text/plain", description="Validated MIME type")
    byte_size: int = Field(default=0, description="Uploaded document byte size")
    chunk_count: int = Field(default=0, description="Number of indexed chunks")
    embedding_model: str = Field(default="", description="Embedding model identifier")
    embedding_dim: int = Field(default=0, description="Embedding vector dimension")
    qdrant_collection: str = Field(
        default="", description="Target dimension-safe Qdrant collection name"
    )
    status: str = Field(default="ready", description="Document lifecycle status")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="UTC creation timestamp",
    )
    indexed_chunks: int = Field(description="Total chunks generated and indexed")
    chunk_ids: list[str] = Field(
        description="Unique deterministic IDs of created chunks"
    )
    source: str = Field(description="Document source identifier")
    tenant_id: str = Field(description="Tenant ID boundary where chunks reside")


class DocumentIngestionPipeline:
    """Pipelines documents (TXT, MD, PDF) into SQL catalog + dense Qdrant storage."""

    def __init__(self, retriever: DenseRetriever | None = None) -> None:
        self.retriever = retriever or default_dense_retriever

    def chunk_text(
        self,
        content: str,
        source: str,
        tenant_id: str,
        metadata: dict[str, Any] | None = None,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        document_id: str | None = None,
    ) -> list[DocumentChunk]:
        """Split text into overlapping chunks with deterministic identifiers."""
        normalized_content = normalize_text(content)

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            separators=["\n\n", "\n", ". ", "; ", ", ", " ", ""],
        )

        raw_chunks = splitter.split_text(normalized_content)
        source_slug = (
            re.sub(r"[^a-zA-Z0-9_\-]+", "-", source.lower()).strip("-") or "doc"
        )

        chunks: list[DocumentChunk] = []
        base_meta = metadata.copy() if metadata else {}

        for idx, text in enumerate(raw_chunks):
            content_hash = hashlib.sha256(f"{tenant_id}:{text}".encode()).hexdigest()[
                :8
            ]
            chunk_id = f"{source_slug}-{idx}-{content_hash}"
            chunk_meta = {
                **base_meta,
                "chunk_index": idx,
                "total_chunks": len(raw_chunks),
                "source": source,
                "tenant_id": tenant_id,
            }
            if document_id:
                chunk_meta["document_id"] = document_id

            chunks.append(
                DocumentChunk(
                    chunk_id=chunk_id,
                    content=text,
                    tenant_id=tenant_id,
                    source=source,
                    metadata=chunk_meta,
                )
            )

        return chunks

    async def _create_catalog_row(
        self,
        *,
        doc_uuid: uuid.UUID,
        tenant_id: str,
        created_by: str,
        filename: str,
        content_type: str,
        byte_size: int,
        embedding_model: str,
        embedding_dim: int,
        qdrant_collection: str,
    ) -> datetime:
        from app.db.repositories.rag_document_repo import RAGDocumentRepository
        from app.db.session import get_db_session

        async with get_db_session() as session:
            row = await RAGDocumentRepository(session).create_document(
                tenant_id,
                document_id=doc_uuid,
                created_by=created_by,
                filename=filename,
                content_type=content_type,
                byte_size=byte_size,
                embedding_model=embedding_model,
                embedding_dim=embedding_dim,
                qdrant_collection=qdrant_collection,
                status="processing",
            )
            return row.created_at

    async def _update_catalog_status(
        self,
        *,
        tenant_id: str,
        doc_uuid: uuid.UUID,
        status: str,
        chunk_count: int | None = None,
        error_message: str | None = None,
    ) -> None:
        from app.db.repositories.rag_document_repo import RAGDocumentRepository
        from app.db.session import get_db_session

        async with get_db_session() as session:
            await RAGDocumentRepository(session).update_status(
                tenant_id,
                doc_uuid,
                status=status,
                chunk_count=chunk_count,
                error_message=error_message,
            )

    def _vector_meta(self) -> tuple[str, int, str]:
        store = self.retriever.vector_store
        provider = store.embedding_provider
        return provider.model_name, int(store.dimension), store.collection_name

    async def ingest(
        self,
        request: DocumentIngestRequest,
        tenant_id: str,
        *,
        created_by: str = "system",
        persist_catalog: bool = True,
    ) -> DocumentIngestResponse:
        """Process, parse, chunk, and index raw text using dual-write state machine."""
        from app.core.identity_state import (
            authorize_bound_effect,
            authorize_effect,
            current_authority,
        )

        lease = current_authority.get()
        await authorize_bound_effect(tenant_id, "rag:write")
        if lease is not None:
            await authorize_effect("rag:write")
            if tenant_id != lease.claims["tid"]:
                from fastapi import HTTPException

                raise HTTPException(404, "Not found")
            created_by = str(lease.claims["sub"])
            request = request.model_copy(deep=True)
            request.metadata = {**request.metadata, "owner_uid": created_by}

        safe_source = sanitize_filename(request.source, default="document.txt")
        parser = get_parser(filename=safe_source, is_raw_text=True)
        raw_bytes = request.content.encode("utf-8")
        byte_size = len(raw_bytes)
        embedding_model, embedding_dim, collection = self._vector_meta()

        # Respect rag_documents CHECK (byte_size > 0) and handle empty text cleanly.
        if byte_size == 0 or not request.content.strip():
            return DocumentIngestResponse(
                id=str(uuid.uuid4()),
                filename=safe_source,
                content_type="text/plain",
                byte_size=max(0, byte_size),
                chunk_count=0,
                embedding_model=embedding_model,
                embedding_dim=embedding_dim,
                qdrant_collection=collection,
                status="ready",
                indexed_chunks=0,
                chunk_ids=[],
                source=request.source,
                tenant_id=tenant_id,
            )

        doc_uuid = uuid.uuid4()
        doc_id_str = str(request.metadata.get("document_id") or doc_uuid)
        created_at = datetime.now(UTC)

        if persist_catalog:
            created_at = await self._create_catalog_row(
                doc_uuid=doc_uuid,
                tenant_id=tenant_id,
                created_by=created_by,
                filename=safe_source,
                content_type="text/plain",
                byte_size=byte_size,
                embedding_model=embedding_model,
                embedding_dim=embedding_dim,
                qdrant_collection=collection,
            )

        try:
            parsed = await asyncio.to_thread(
                parser.parse_text,
                request.content,
                safe_source,
                request.metadata,
            )
            merged_metadata = {**request.metadata, **parsed.metadata}
            chunks = self.chunk_text(
                content=parsed.content,
                source=request.source,
                tenant_id=tenant_id,
                metadata=merged_metadata,
                chunk_size=request.chunk_size,
                chunk_overlap=request.chunk_overlap,
                document_id=doc_id_str,
            )
            if lease is not None:
                for chunk in chunks:
                    chunk.metadata["owner_uid"] = created_by
                await authorize_effect("rag:write")

            if chunks:
                await self.retriever.index_documents(chunks)

            if persist_catalog:
                await self._update_catalog_status(
                    tenant_id=tenant_id,
                    doc_uuid=doc_uuid,
                    status="ready",
                    chunk_count=len(chunks),
                )
        except Exception as exc:
            if persist_catalog:
                try:
                    await self._update_catalog_status(
                        tenant_id=tenant_id,
                        doc_uuid=doc_uuid,
                        status="failed",
                        error_message=str(exc),
                    )
                except Exception as update_exc:
                    logger.warning(
                        "Failed to mark RAG document %s as failed: %s",
                        doc_uuid,
                        type(update_exc).__name__,
                    )
            raise

        chunk_ids = [c.chunk_id for c in chunks]
        return DocumentIngestResponse(
            id=str(doc_uuid),
            filename=safe_source,
            content_type=parsed.mime_type,
            byte_size=byte_size,
            chunk_count=len(chunks),
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
            qdrant_collection=collection,
            status="ready",
            created_at=created_at,
            indexed_chunks=len(chunks),
            chunk_ids=chunk_ids,
            source=request.source,
            tenant_id=tenant_id,
        )

    async def ingest_file_bytes(
        self,
        data: bytes,
        filename: str,
        tenant_id: str,
        mime_type: str | None = None,
        metadata: dict[str, Any] | None = None,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        *,
        created_by: str = "system",
        require_pdf_magic: bool = False,
        persist_catalog: bool = True,
    ) -> DocumentIngestResponse:
        """Ingest raw file bytes (TXT, MD, PDF) using the dual-write state machine."""
        from app.core.identity_state import (
            authorize_bound_effect,
            authorize_effect,
            current_authority,
        )

        lease = current_authority.get()
        await authorize_bound_effect(tenant_id, "rag:write")
        if lease is not None:
            await authorize_effect("rag:write")
            if tenant_id != lease.claims["tid"]:
                from fastapi import HTTPException

                raise HTTPException(404, "Not found")
            created_by = str(lease.claims["sub"])

        safe_name = sanitize_filename(filename, default="document.txt")
        parser = get_parser(filename=safe_name, mime_type=mime_type)
        byte_size = len(data)
        if byte_size == 0:
            raise ValueError("Uploaded file is empty.")

        embedding_model, embedding_dim, collection = self._vector_meta()
        doc_uuid = uuid.uuid4()
        created_at = datetime.now(UTC)
        resolved_content_type = mime_type or (
            "application/pdf"
            if isinstance(parser, PDFParser)
            else "text/markdown"
            if safe_name.lower().endswith(".md")
            else "text/plain"
        )

        if persist_catalog:
            created_at = await self._create_catalog_row(
                doc_uuid=doc_uuid,
                tenant_id=tenant_id,
                created_by=created_by,
                filename=safe_name,
                content_type=resolved_content_type,
                byte_size=byte_size,
                embedding_model=embedding_model,
                embedding_dim=embedding_dim,
                qdrant_collection=collection,
            )

        try:
            if isinstance(parser, PDFParser):
                parsed = await asyncio.to_thread(
                    parser.parse_bytes,
                    data,
                    safe_name,
                    metadata,
                    require_pdf_magic=require_pdf_magic,
                )
            else:
                parsed = await asyncio.to_thread(
                    parser.parse_bytes,
                    data,
                    safe_name,
                    metadata,
                )

            chunk_meta = dict(parsed.metadata)
            if lease is not None:
                chunk_meta["owner_uid"] = created_by

            chunks = self.chunk_text(
                content=parsed.content,
                source=safe_name,
                tenant_id=tenant_id,
                metadata=chunk_meta,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                document_id=str(doc_uuid),
            )
            if lease is not None:
                await authorize_effect("rag:write")

            if chunks:
                await self.retriever.index_documents(chunks)

            if persist_catalog:
                await self._update_catalog_status(
                    tenant_id=tenant_id,
                    doc_uuid=doc_uuid,
                    status="ready",
                    chunk_count=len(chunks),
                )
        except Exception as exc:
            if persist_catalog:
                try:
                    await self._update_catalog_status(
                        tenant_id=tenant_id,
                        doc_uuid=doc_uuid,
                        status="failed",
                        error_message=str(exc),
                    )
                except Exception as update_exc:
                    logger.warning(
                        "Failed to mark RAG document %s as failed: %s",
                        doc_uuid,
                        type(update_exc).__name__,
                    )
            raise

        chunk_ids = [c.chunk_id for c in chunks]
        return DocumentIngestResponse(
            id=str(doc_uuid),
            filename=safe_name,
            content_type=parsed.mime_type,
            byte_size=byte_size,
            chunk_count=len(chunks),
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
            qdrant_collection=collection,
            status="ready",
            created_at=created_at,
            indexed_chunks=len(chunks),
            chunk_ids=chunk_ids,
            source=safe_name,
            tenant_id=tenant_id,
        )


default_ingestion_pipeline = DocumentIngestionPipeline()
