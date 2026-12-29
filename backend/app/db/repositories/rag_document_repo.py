"""Repository for rag_documents catalog and dual-write state machine."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select

from app.db.models import RAGDocumentModel

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class RAGDocumentRepository:
    """Tenant-scoped SQL persistence for RAG document catalog metadata."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_document(
        self,
        tenant_id: str,
        *,
        created_by: str,
        filename: str,
        content_type: str,
        byte_size: int,
        embedding_model: str,
        embedding_dim: int,
        qdrant_collection: str,
        status: str = "processing",
        document_id: uuid.UUID | None = None,
    ) -> RAGDocumentModel:
        """Insert a new RAG document record in processing status."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        now = datetime.now(UTC)
        row = RAGDocumentModel(
            id=document_id or uuid.uuid4(),
            tenant_id=tenant_id,
            created_by=created_by,
            filename=filename[:255],
            content_type=content_type[:100],
            byte_size=int(byte_size),
            chunk_count=0,
            embedding_model=embedding_model[:100],
            embedding_dim=int(embedding_dim),
            qdrant_collection=qdrant_collection[:100],
            status=status,
            created_at=now,
            updated_at=now,
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def get_document(
        self, tenant_id: str, document_id: uuid.UUID
    ) -> RAGDocumentModel | None:
        """Fetch a RAG document strictly scoped by tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(RAGDocumentModel).where(
            RAGDocumentModel.tenant_id == tenant_id,
            RAGDocumentModel.id == document_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_documents(
        self,
        tenant_id: str,
        *,
        include_deleting: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[RAGDocumentModel]:
        """List tenant RAG documents ordered newest-first."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(RAGDocumentModel).where(RAGDocumentModel.tenant_id == tenant_id)
        if not include_deleting:
            stmt = stmt.where(RAGDocumentModel.status != "deleting")
        stmt = (
            stmt.order_by(RAGDocumentModel.created_at.desc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 200)))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_status(
        self,
        tenant_id: str,
        document_id: uuid.UUID,
        *,
        status: str,
        chunk_count: int | None = None,
        error_message: str | None = None,
    ) -> RAGDocumentModel | None:
        """Transition a RAG document's dual-write state."""
        row = await self.get_document(tenant_id, document_id)
        if row is None:
            return None
        row.status = status
        if chunk_count is not None:
            row.chunk_count = max(0, int(chunk_count))
        row.error_message = error_message[:500] if error_message is not None else None
        row.updated_at = datetime.now(UTC)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete_document(self, tenant_id: str, document_id: uuid.UUID) -> bool:
        """Delete a tenant-scoped RAG document record."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = delete(RAGDocumentModel).where(
            RAGDocumentModel.tenant_id == tenant_id,
            RAGDocumentModel.id == document_id,
        )
        result: Any = await self.session.execute(stmt)
        await self.session.commit()
        return int(result.rowcount or 0) == 1

    async def count_ready_documents(self, tenant_id: str) -> int:
        """Count ready RAG documents owned by tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(func.count(RAGDocumentModel.id)).where(
            RAGDocumentModel.tenant_id == tenant_id,
            RAGDocumentModel.status == "ready",
        )
        return int((await self.session.execute(stmt)).scalar() or 0)
