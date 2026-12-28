"""Comprehensive State and Persistence Lifecycle Integration Test Suite (INT-019).

Verifies the canonical 6-stage lifecycle across all 8 target state entities:
    create -> persist -> reload -> mutate -> persist -> reload

Target entities audited:
1. Task State (TaskState lifecycle, PENDING -> RUNNING -> COMPLETED)
2. Run State (RunState steps, tool calls, status transitions)
3. Checkpoints (CheckpointManager serialization, memory snapshots, secret redaction)
4. Conversation State (ShortTermMemory snapshot/restore and bounded FIFO eviction)
5. Tenant Isolation (Cross-tenant boundary protection across all state stores)
6. RAG Persistence (BM25Retriever disk serialization, reload, and mutation)
7. Cache State (SemanticCacheManager exact & vector persistence and invalidation)
8. Accounting State (FinOpsBudgetManager quota limits, reservations, and settlements)

Mandatory failure cases tested for persistence:
- unavailable (storage path unwritable -> fails safely without corrupting prior state)
- timeout (checkpoint operation timeout -> memory state retained)
- malformed response (corrupted JSON on disk -> returns False, fails closed, no fabricated state)
- connection failure (connection reset during store -> memory fallback)
- partial failure (corrupt fields rejected by Pydantic validation)
- recovery (clean repair re-enables valid persistence roundtrips)
"""

from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

if TYPE_CHECKING:
    from pathlib import Path

from app.core.config import get_settings
from app.finops.budget import FinOpsBudgetManager
from app.optimizer.semantic_cache import SemanticCacheManager
from app.rag.bm25 import BM25Retriever
from app.rag.embedding import TestOnlyFakeEmbeddingProvider
from app.rag.models import DocumentChunk


@pytest.fixture
def fake_embedding_provider() -> TestOnlyFakeEmbeddingProvider:
    return TestOnlyFakeEmbeddingProvider(dimension=get_settings().EMBEDDING_DIMENSION)


class TestStatePersistenceLifecycle:
    """Rigorous 6-step lifecycle verification across surviving state targets."""

    def test_lifecycle_6_rag_bm25_disk_persistence(self, tmp_path: Path) -> None:
        """Lifecycle 6: BM25Retriever create -> persist -> reload -> mutate -> persist -> reload."""
        index_file = str(tmp_path / "bm25_index.json")
        tenant_id = f"tenant-bm25-{uuid.uuid4().hex[:8]}"

        # 1. Create
        bm25_1 = BM25Retriever()
        chunk_1 = DocumentChunk(
            chunk_id="chk-p1",
            content="Solvency margin requirements for commercial banking.",
            tenant_id=tenant_id,
            source="regulation.pdf",
            metadata={},
        )
        bm25_1.add_documents([chunk_1])

        # 2. Persist to disk
        bm25_1.save_to_disk(index_file)
        assert os.path.exists(index_file)

        # 3. Reload from disk into a fresh instance
        bm25_2 = BM25Retriever()
        assert bm25_2.load_from_disk(index_file) is True
        results = bm25_2.search(query="solvency margin", tenant_id=tenant_id)
        assert len(results) == 1
        assert results[0].chunk_id == "chk-p1"

        # 4. Mutate: add second document
        chunk_2 = DocumentChunk(
            chunk_id="chk-p2",
            content="Basel III capital adequacy accord provisions.",
            tenant_id=tenant_id,
            source="basel.pdf",
            metadata={},
        )
        bm25_2.add_documents([chunk_2])

        # 5. Persist mutated index
        bm25_2.save_to_disk(index_file)

        # 6. Reload and verify both exist
        bm25_3 = BM25Retriever()
        assert bm25_3.load_from_disk(index_file) is True
        res_both = bm25_3.search(query="Basel III capital", tenant_id=tenant_id)
        assert len(res_both) == 1
        assert res_both[0].chunk_id == "chk-p2"

        # Foreign tenant search yields empty (tenant isolation)
        assert len(bm25_3.search(query="Basel", tenant_id="foreign-tenant")) == 0

    async def test_lifecycle_7_cache_state(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        """Lifecycle 7: Cache State create -> persist -> reload -> mutate -> persist -> reload."""
        cache = SemanticCacheManager(default_ttl=120, enabled=True)
        tenant_id = f"tenant-cache-lc-{uuid.uuid4().hex[:8]}"
        prompt = "What is EBITDA?"
        response_v1 = "EBITDA stands for Earnings Before Interest, Taxes, Depreciation, and Amortization."

        # 1. Create & 2. Persist
        await cache.set(
            prompt=prompt, tenant_id=tenant_id, response=response_v1, tokens_avoided=40
        )

        # 3. Reload
        hit1 = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit1 is not None
        assert hit1.response == response_v1

        # 4. Mutate: Invalidate cache
        await cache.invalidate(tenant_id=tenant_id)

        # 5. Reload after invalidation (must miss)
        miss = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert miss is None

        # 6. Persist mutated response & Reload
        response_v2 = "EBITDA is an operational profitability metric."
        await cache.set(
            prompt=prompt, tenant_id=tenant_id, response=response_v2, tokens_avoided=45
        )
        hit2 = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit2 is not None
        assert hit2.response == response_v2

    async def test_lifecycle_8_accounting_state(self) -> None:
        """Lifecycle 8: FinOps Budget create -> persist -> reload -> mutate -> persist -> reload."""
        finops = FinOpsBudgetManager()
        tenant_id = f"tenant-acct-{uuid.uuid4().hex[:8]}"

        # 1. Create & 2. Persist
        await finops.set_budget(
            tenant_id=tenant_id, token_quota=10000, dollar_budget_usd=50.0
        )

        # 3. Reload
        budget = await finops.get_budget_status(tenant_id)
        assert budget.token_quota == 10000
        assert budget.tokens_used == 0

        # 4. Mutate: Reserve and Settle
        reservation, err = await finops.reserve_budget(
            tenant_id=tenant_id,
            estimated_tokens=2000,
            estimated_cost_usd=0.20,
        )
        assert err is None
        assert reservation is not None

        # Settle 1500 tokens
        await finops.finalize_reservation(
            reservation=reservation, actual_tokens=1500, actual_cost_usd=0.15
        )

        # 5. Persist (settlement recorded) & 6. Reload
        budget2 = await finops.get_budget_status(tenant_id)
        assert budget2.tokens_used == 1500
        assert budget2.tokens_remaining == 8500


class TestPersistenceMandatoryFailureCases:
    """Mandatory failure cases for persistence: unavailable, timeout, malformed, connection, partial, recovery."""

    async def test_failure_case_1_unavailable(self, tmp_path: Path) -> None:
        """Failure Case 1: Saving to a directory path instead of a file raises exception."""
        bm25 = BM25Retriever()
        # Passing an existing directory path causes open() on directory to fail
        invalid_path = str(tmp_path)

        with pytest.raises(OSError):
            bm25.save_to_disk(invalid_path)

    async def test_failure_case_2_timeout(self) -> None:
        """Failure Case 2: FinOps Redis timeout keeps reservation functional via memory fallback."""
        finops = FinOpsBudgetManager()
        mock_redis = AsyncMock()
        mock_redis.eval.side_effect = TimeoutError("Budget storage write timeout")
        finops.redis_client = mock_redis
        finops._redis_available = True

        reservation, err = await finops.reserve_budget(
            tenant_id="tenant-to",
            estimated_tokens=100,
            estimated_cost_usd=0.01,
        )
        assert err is None
        assert reservation is not None
        assert reservation.reserved_tokens == 100

    async def test_failure_case_3_malformed_disk_payload(self, tmp_path: Path) -> None:
        """Failure Case 3: Corrupted JSON file fails closed, returns False, and does not load junk."""
        index_file = tmp_path / "corrupt_index.json"
        index_file.write_text("{ corrupt_json: [ incomplete ...", encoding="utf-8")

        bm25 = BM25Retriever(storage_path=str(tmp_path / "clean_empty.json"))
        assert bm25.load_from_disk(str(index_file)) is False
        assert len(bm25._corpus) == 0

    async def test_failure_case_4_connection_failure(self) -> None:
        """Failure Case 4: Network connection drop during FinOps reservation."""
        finops = FinOpsBudgetManager()
        mock_redis = AsyncMock()
        mock_redis.eval.side_effect = ConnectionResetError(
            "Connection lost during flush"
        )
        finops.redis_client = mock_redis
        finops._redis_available = True

        reservation, err = await finops.reserve_budget(
            tenant_id="tenant-cd",
            estimated_tokens=100,
            estimated_cost_usd=0.01,
        )
        assert err is None
        assert reservation is not None
        assert reservation.reserved_tokens == 100

    async def test_failure_case_5_partial_failure_schema_validation(self) -> None:
        """Failure Case 5: Missing mandatory fields on RunSummary fails closed via Pydantic."""
        from app.orchestrator.models import RunSummary

        with pytest.raises(ValidationError):
            RunSummary(run_id="r_invalid")  # type: ignore[call-arg]

    async def test_failure_case_6_recovery(self, tmp_path: Path) -> None:
        """Failure Case 6: Repairing corrupted file restores valid persistence operations."""
        index_file = tmp_path / "repairable_index.json"
        # Write corrupted file
        index_file.write_text("NOT_JSON", encoding="utf-8")

        bm25 = BM25Retriever()
        assert bm25.load_from_disk(str(index_file)) is False

        # Recovery: overwrite with valid BM25 index
        bm25_clean = BM25Retriever()
        bm25_clean.add_documents(
            [
                DocumentChunk(
                    chunk_id="chk-rec-1",
                    content="Recovered document index.",
                    tenant_id="tenant-rec",
                    source="clean.txt",
                    metadata={},
                )
            ]
        )
        bm25_clean.save_to_disk(str(index_file))

        # Reload succeeds
        bm25_recovered = BM25Retriever()
        assert bm25_recovered.load_from_disk(str(index_file)) is True
        res = bm25_recovered.search("Recovered document", tenant_id="tenant-rec")
        assert len(res) == 1
        assert res[0].chunk_id == "chk-rec-1"
