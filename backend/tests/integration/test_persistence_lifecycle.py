"""State and Persistence Lifecycle Integration Test Suite (v1.0 SQL + Cache)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.db.repositories.rag_document_repo import RAGDocumentRepository
from app.db.session import get_db_session
from app.finops.budget import FinOpsBudgetManager
from app.optimizer.semantic_cache import SemanticCacheManager
from app.rag.embedding import TestOnlyFakeEmbeddingProvider


@pytest.fixture
def fake_embedding_provider() -> TestOnlyFakeEmbeddingProvider:
    return TestOnlyFakeEmbeddingProvider(dimension=get_settings().EMBEDDING_DIMENSION)


class TestStatePersistenceLifecycle:
    async def test_lifecycle_rag_document_catalog_sql(self) -> None:
        """RAGDocumentRepository dual-write state lifecycle: processing -> ready -> deleting -> deleted."""
        tenant_id = f"tenant-rag-lc-{uuid.uuid4().hex[:8]}"
        async with get_db_session() as session:
            repo = RAGDocumentRepository(session)
            doc = await repo.create_document(
                tenant_id,
                created_by="user-1",
                filename="report.pdf",
                content_type="application/pdf",
                byte_size=1024,
                embedding_model="text-embedding-004",
                embedding_dim=768,
                qdrant_collection="jakeai_docs_gemini_768",
                status="processing",
            )
            assert doc.status == "processing"

            ready = await repo.update_status(
                tenant_id, doc.id, status="ready", chunk_count=4
            )
            assert ready is not None and ready.status == "ready"
            assert ready.chunk_count == 4

            deleting = await repo.update_status(tenant_id, doc.id, status="deleting")
            assert deleting is not None and deleting.status == "deleting"
            assert await repo.list_documents(tenant_id, include_deleting=False) == []
            assert len(await repo.list_documents(tenant_id, include_deleting=True)) == 1

            assert await repo.delete_document(tenant_id, doc.id) is True
            assert await repo.get_document(tenant_id, doc.id) is None

    async def test_lifecycle_cache_state(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        cache = SemanticCacheManager(default_ttl=120, enabled=True)
        tenant_id = f"tenant-cache-lc-{uuid.uuid4().hex[:8]}"
        prompt = "What is EBITDA?"
        response_v1 = "EBITDA stands for Earnings Before Interest, Taxes, Depreciation, and Amortization."

        await cache.set(
            prompt=prompt, tenant_id=tenant_id, response=response_v1, tokens_avoided=40
        )
        hit1 = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit1 is not None and hit1.response == response_v1

        await cache.invalidate(tenant_id=tenant_id)
        assert await cache.get(prompt=prompt, tenant_id=tenant_id) is None

        response_v2 = "EBITDA is an operational profitability metric."
        await cache.set(
            prompt=prompt, tenant_id=tenant_id, response=response_v2, tokens_avoided=45
        )
        hit2 = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit2 is not None and hit2.response == response_v2

    async def test_lifecycle_accounting_state(self) -> None:
        finops = FinOpsBudgetManager()
        tenant_id = f"tenant-acct-{uuid.uuid4().hex[:8]}"

        await finops.set_budget(
            tenant_id=tenant_id, token_quota=10000, dollar_budget_usd=50.0
        )
        budget = await finops.get_budget_status(tenant_id)
        assert budget.token_quota == 10000
        assert budget.tokens_used == 0

        reservation, err = await finops.reserve_budget(
            tenant_id=tenant_id, estimated_tokens=2000, estimated_cost_usd=0.20
        )
        assert err is None and reservation is not None
        await finops.finalize_reservation(
            reservation=reservation, actual_tokens=1500, actual_cost_usd=0.15
        )
        budget2 = await finops.get_budget_status(tenant_id)
        assert budget2.tokens_used == 1500
        assert budget2.tokens_remaining == 8500


class TestPersistenceMandatoryFailureCases:
    async def test_failure_case_redis_timeout_and_reset(self) -> None:
        finops = FinOpsBudgetManager()
        mock_redis = AsyncMock()
        mock_redis.eval.side_effect = TimeoutError("Budget storage write timeout")
        finops.redis_client = mock_redis
        finops._redis_available = True

        reservation, err = await finops.reserve_budget(
            tenant_id="tenant-to", estimated_tokens=100, estimated_cost_usd=0.01
        )
        assert err is None and reservation is not None

        mock_redis.eval.side_effect = ConnectionResetError("Connection lost")
        reservation2, err2 = await finops.reserve_budget(
            tenant_id="tenant-cd", estimated_tokens=100, estimated_cost_usd=0.01
        )
        assert err2 is None and reservation2 is not None

    async def test_failure_case_schema_validation(self) -> None:
        from app.orchestrator.models import RunSummary

        with pytest.raises(ValidationError):
            RunSummary(run_id="r_invalid")  # type: ignore[call-arg]
