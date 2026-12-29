"""Lean Dense Qdrant Retriever with strict multi-tenant isolation."""

from __future__ import annotations

import logging
import time

from app.rag.models import DocumentChunk, RetrievalResult
from app.rag.vector_store import QdrantVectorStore

logger = logging.getLogger(__name__)


class DenseRetriever:
    """Tenant-isolated dense vector retriever backed strictly by Qdrant."""

    def __init__(self, vector_store: QdrantVectorStore | None = None) -> None:
        self.vector_store = vector_store or QdrantVectorStore()

    async def index_documents(self, chunks: list[DocumentChunk]) -> None:
        """Index document chunks into the dense Qdrant vector store."""
        if not chunks:
            return
        from app.core.identity_state import authorize_bound_effect

        for tenant in {c.tenant_id for c in chunks}:
            await authorize_bound_effect(tenant, "rag:write")
        await self.vector_store.upsert(chunks)

    async def delete_document(
        self,
        tenant_id: str,
        document_id: str,
        *,
        collection_name: str | None = None,
    ) -> None:
        """Delete all vectors belonging to (tenant_id, document_id) from Qdrant."""
        from app.core.identity_state import authorize_bound_effect

        await authorize_bound_effect(tenant_id, "rag:write")
        await self.vector_store.delete_by_document_id(
            tenant_id=tenant_id,
            document_id=document_id,
            collection_name=collection_name,
        )

    async def retrieve(
        self,
        query: str,
        tenant_id: str,
        top_k: int = 5,
        candidate_pool: int | None = None,
    ) -> RetrievalResult:
        """Execute tenant-isolated dense retrieval from Qdrant."""
        from app.core.identity_state import (
            authorize_bound_effect,
            authorize_effect,
            current_authority,
        )

        lease = current_authority.get()
        await authorize_bound_effect(tenant_id, "rag:read")
        if lease is not None:
            await authorize_effect("rag:read")
            if tenant_id != lease.claims["tid"]:
                from fastapi import HTTPException

                raise HTTPException(404, "Not found")

        start_time = time.time()
        limit = max(top_k, candidate_pool) if candidate_pool is not None else top_k
        candidates = await self.vector_store.search(
            query=query,
            tenant_id=tenant_id,
            top_k=limit,
        )

        # Defense-in-depth strict tenant post-filter.
        valid_dense = [c for c in candidates if c.tenant_id == tenant_id]
        if lease is not None:
            await authorize_effect("rag:read")

        latency_ms = round((time.time() - start_time) * 1000, 2)
        return RetrievalResult(
            query=query,
            tenant_id=tenant_id,
            chunks=valid_dense[:top_k],
            total_candidates=len(valid_dense),
            latency_ms=latency_ms,
            retrieval_mode="dense_only",
            degraded=False,
            dense_candidate_count=len(valid_dense),
            sparse_candidate_count=0,
        )


default_dense_retriever = DenseRetriever()


def get_dense_retriever() -> DenseRetriever:
    """Singleton getter for DenseRetriever."""
    global default_dense_retriever
    return default_dense_retriever
