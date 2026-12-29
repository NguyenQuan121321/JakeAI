"""Qdrant Vector Store Integration Test Suite (Dense-Only v1.0)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config import get_settings
from app.rag.embedding import TestOnlyFakeEmbeddingProvider
from app.rag.models import DocumentChunk
from app.rag.retriever import DenseRetriever
from app.rag.vector_store import (
    DimensionMismatchError,
    QdrantVectorStore,
    VectorStoreUnavailableError,
)


@pytest.fixture
def fake_embedding_provider() -> TestOnlyFakeEmbeddingProvider:
    return TestOnlyFakeEmbeddingProvider(dimension=get_settings().EMBEDDING_DIMENSION)


@pytest.mark.asyncio
class TestQdrantIntegrationAuthorities:
    async def test_qdrant_vector_store_upsert_search_delete_and_tenant_isolation(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        col_name = f"jakeai_docs_test_{uuid.uuid4().hex[:8]}"
        store = QdrantVectorStore(
            collection_name=col_name,
            embedding_provider=fake_embedding_provider,
            allow_memory_fallback=True,
        )

        tenant_a = f"tenant-qa-{uuid.uuid4().hex[:8]}"
        tenant_b = f"tenant-qb-{uuid.uuid4().hex[:8]}"
        doc_a_id = str(uuid.uuid4())
        doc_b_id = str(uuid.uuid4())

        chunks_a = [
            DocumentChunk(
                chunk_id="chunk-a1",
                content="Enterprise balance sheet reveals high liquidity and cash surplus.",
                tenant_id=tenant_a,
                source="annual_report_2025.txt",
                metadata={"document_id": doc_a_id, "chunk_index": 0},
            ),
        ]
        chunks_b = [
            DocumentChunk(
                chunk_id="chunk-b1",
                content="Foreign tenant secret confidential acquisition target document.",
                tenant_id=tenant_b,
                source="mna_confidential.txt",
                metadata={"document_id": doc_b_id, "chunk_index": 0},
            ),
        ]

        await store.upsert(chunks_a)
        await store.upsert(chunks_b)

        results_a = await store.search(
            query="balance sheet liquidity", tenant_id=tenant_a, top_k=5
        )
        assert len(results_a) > 0
        assert all(doc.tenant_id == tenant_a for doc in results_a)

        results_b = await store.search(
            query="balance sheet liquidity", tenant_id=tenant_b, top_k=5
        )
        assert all(doc.tenant_id == tenant_b for doc in results_b)

        # Cross-tenant delete is a no-op for Tenant A's document.
        await store.delete_by_document_id(tenant_b, doc_a_id)
        assert len(await store.search("balance sheet", tenant_a, top_k=5)) > 0

        # Authorized delete removes Tenant A's vectors.
        await store.delete_by_document_id(tenant_a, doc_a_id)
        assert len(await store.search("balance sheet", tenant_a, top_k=5)) == 0

    async def test_dense_retriever_returns_dense_only_mode(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        col_name = f"jakeai_docs_dr_{uuid.uuid4().hex[:8]}"
        store = QdrantVectorStore(
            collection_name=col_name,
            embedding_provider=fake_embedding_provider,
            allow_memory_fallback=True,
        )
        retriever = DenseRetriever(vector_store=store)

        tenant_id = f"tenant-dr-{uuid.uuid4().hex[:8]}"
        chunks = [
            DocumentChunk(
                chunk_id="chk-dr-1",
                content="Deep reinforcement learning accelerates algorithmic trading.",
                tenant_id=tenant_id,
                source="ai_trading.txt",
                metadata={"document_id": "doc-1", "chunk_index": 0},
            ),
            DocumentChunk(
                chunk_id="chk-dr-2",
                content="Quantitative statistical arbitrage strategies require low latency.",
                tenant_id=tenant_id,
                source="quant_strategies.txt",
                metadata={"document_id": "doc-2", "chunk_index": 0},
            ),
        ]
        await retriever.index_documents(chunks)
        result = await retriever.retrieve(
            query="algorithmic trading reinforcement learning",
            tenant_id=tenant_id,
            top_k=2,
        )
        assert len(result.chunks) == 2
        assert result.tenant_id == tenant_id
        assert result.retrieval_mode == "dense_only"
        assert result.degraded is False


@pytest.mark.asyncio
class TestQdrantMandatoryFailureCases:
    async def test_failure_case_unavailable_strict_raises_503_error(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        store = QdrantVectorStore(
            url="http://127.0.0.1:59998",
            embedding_provider=fake_embedding_provider,
            allow_memory_fallback=False,
        )
        chunk = DocumentChunk(
            chunk_id="c-unavail",
            content="Strict mode refuses RAM mirroring.",
            tenant_id="tenant-unavail",
            source="strict.txt",
            metadata={"document_id": "doc-strict", "chunk_index": 0},
        )
        with pytest.raises(VectorStoreUnavailableError):
            await store.upsert([chunk])
        assert store._is_qdrant_available is False

    async def test_failure_case_timeout_with_test_double(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        store = QdrantVectorStore(
            embedding_provider=fake_embedding_provider,
            allow_memory_fallback=True,
        )
        mock_client = AsyncMock()
        mock_client.query_points.side_effect = TimeoutError("Qdrant query timed out")
        mock_client.search.side_effect = TimeoutError("Qdrant query timed out")
        store._client = mock_client
        store._is_qdrant_available = True

        tenant_id = "tenant-timeout"
        chunk = DocumentChunk(
            chunk_id="c-timeout",
            content="Memory copy remains accessible for isolated test double.",
            tenant_id=tenant_id,
            source="timeout.txt",
            metadata={"document_id": "doc-to", "chunk_index": 0},
        )
        store._memory_vectors[tenant_id] = {
            "c-timeout": (chunk, fake_embedding_provider.embed_text("test")),
        }

        results = await store.search(query="Memory copy", tenant_id=tenant_id)
        assert len(results) == 1
        assert results[0].chunk_id == "c-timeout"
        assert store._is_qdrant_available is False

    async def test_failure_case_dimension_mismatch(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        dim = fake_embedding_provider.dimension
        mismatched_dim = dim + 100
        store = QdrantVectorStore(
            dimension=dim,
            embedding_provider=fake_embedding_provider,
        )
        mock_client = AsyncMock()
        mock_client.collection_exists.return_value = True

        class MockColParams:
            vectors = type("V", (), {"size": mismatched_dim})()

        class MockColInfo:
            config = type("C", (), {"params": MockColParams()})()

        mock_client.get_collection.return_value = MockColInfo()

        with patch("qdrant_client.AsyncQdrantClient", return_value=mock_client):
            with pytest.raises(DimensionMismatchError) as exc_info:
                await store._get_client()
            assert f"dimension {mismatched_dim}" in str(exc_info.value)

    async def test_failure_case_connection_failure_and_recovery(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        store = QdrantVectorStore(
            embedding_provider=fake_embedding_provider,
            allow_memory_fallback=False,
        )
        mock_client = AsyncMock()
        mock_client.upsert.side_effect = ConnectionResetError("Connection severed")
        store._client = mock_client
        store._is_qdrant_available = True

        tenant_id = "tenant-recov-qdrant"
        chunk = DocumentChunk(
            chunk_id="c-conn-drop",
            content="Network drop test.",
            tenant_id=tenant_id,
            source="net_drop.txt",
            metadata={"document_id": "doc-drop", "chunk_index": 0},
        )
        with pytest.raises(VectorStoreUnavailableError):
            await store.upsert([chunk])
        assert store._is_qdrant_available is False

        # Recovery re-enables live dense queries.
        mock_recovered_client = AsyncMock()
        mock_recovered_client.collection_exists.return_value = True

        class MockHit:
            def __init__(self, id: str, score: float, payload: dict[str, Any]) -> None:
                self.id = id
                self.score = score
                self.payload = payload

        mock_hit = MockHit(
            id="recov-pt-1",
            score=0.96,
            payload={
                "chunk_id": "chk-recov-1",
                "content": "Live Qdrant vector hit recovered successfully.",
                "tenant_id": tenant_id,
                "document_id": "doc-recov",
                "chunk_index": 0,
                "source": "live_qdrant.txt",
                "metadata": {},
            },
        )
        mock_recovered_client.query_points.return_value = SimpleNamespace(
            points=[mock_hit]
        )
        store._client = mock_recovered_client
        store._is_qdrant_available = True

        results = await store.search(
            query="Live Qdrant vector hit", tenant_id=tenant_id
        )
        assert len(results) == 1
        assert results[0].chunk_id == "chk-recov-1"
        assert results[0].score == 0.96
