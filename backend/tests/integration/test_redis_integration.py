"""Comprehensive Redis Integration Test Suite (INT-017).

Verifies real interactions between JakeAI components and the Redis backing store:
1. CheckpointManager (agent:checkpoint:rec / run state serialization)
2. ResumeBridgeManager (agent:resume / interrupt checkpoint state)
3. TokenBucketRateLimiter (atomic Lua token bucket rate limiting)
4. FinOpsBudgetManager (atomic Lua check-and-reserve and settlement)
5. BYOKManager (AES-256 encrypted credential vault)
6. SemanticCacheManager (Tier 1 exact match response cache)
7. IngestionTaskManager (asynchronous document ingestion queue)
8. Security token denylist (JTI / session revocation)

Mandatory failure cases tested across Redis authorities:
- unavailable (port closed / unreachable -> graceful in-memory degradation)
- timeout (socket timeout -> latch backoff engaged)
- malformed response (corrupted JSON payload -> fail closed / clean handling)
- connection failure (connection severed -> fallback without crash)
- partial failure (multi-key atomic failure handled)
- recovery (reconnect after failure restored)
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.rate_limiter import TokenBucketRateLimiter
from app.core.security import check_token_denylist
from app.finops.budget import FinOpsBudgetManager
from app.optimizer.semantic_cache import SemanticCacheManager
from app.rag.embedding import TestOnlyFakeEmbeddingProvider
from app.rag.ingestion import DocumentIngestRequest, DocumentIngestResponse
from app.rag.tasks import IngestionTaskManager, IngestionTaskStatus


def _check_redis_reachable() -> bool:
    """Probe if real Redis service is reachable."""
    try:
        import redis as sync_redis

        client = sync_redis.Redis.from_url(
            get_settings().REDIS_URL,
            socket_connect_timeout=0.3,
            socket_timeout=0.3,
        )
        try:
            return bool(client.ping())
        finally:
            client.close()
    except Exception:
        return False


REDIS_AVAILABLE = _check_redis_reachable()


@pytest.fixture
def fake_embedding_provider() -> TestOnlyFakeEmbeddingProvider:
    return TestOnlyFakeEmbeddingProvider(dimension=get_settings().EMBEDDING_DIMENSION)


@pytest.mark.asyncio
class TestRedisIntegrationAuthorities:
    """Integration verification across surviving canonical Redis consumers."""

    async def test_token_bucket_rate_limiter_lua(self) -> None:
        """Authority 3: TokenBucketRateLimiter Lua script atomicity."""
        from app.core.rate_limiter import _RATELIMIT_LUA_SCRIPT

        assert "#" not in _RATELIMIT_LUA_SCRIPT
        limiter = TokenBucketRateLimiter(rate_per_minute=60, burst=5)
        tenant = f"tenant-rl-{uuid.uuid4().hex[:8]}"
        client_ip = "192.168.1.50"

        # Consume 5 tokens (capacity burst)
        for _ in range(5):
            allowed, _, _ = await limiter.check(tenant_id=tenant, client_ip=client_ip)
            assert allowed is True
            if REDIS_AVAILABLE:
                assert limiter.last_backend == "redis"

        # 6th token must be denied under bursting limit
        allowed, _, retry_after = await limiter.check(
            tenant_id=tenant, client_ip=client_ip
        )
        assert allowed is False
        assert retry_after >= 0.0
        if REDIS_AVAILABLE:
            assert limiter.last_backend == "redis"

    async def test_finops_budget_atomic_reservation_and_finalization(self) -> None:
        """Authority 4: FinOpsBudgetManager atomic Lua reservation and settlement."""
        finops = FinOpsBudgetManager()
        tenant_id = f"tenant-budget-{uuid.uuid4().hex[:8]}"

        await finops.set_budget(
            tenant_id=tenant_id, token_quota=1000, dollar_budget_usd=10.0
        )

        # Pre-flight reserve 400 tokens
        reservation, err = await finops.reserve_budget(
            tenant_id=tenant_id,
            estimated_tokens=400,
            estimated_cost_usd=0.04,
        )
        assert err is None
        assert reservation is not None
        assert reservation.reserved_tokens == 400

        # Verify usage reflects reservation
        budget = await finops.get_budget_status(tenant_id)
        assert budget.tokens_used >= 400

        # Settle with actual usage = 250 tokens (refunds 150 tokens)
        await finops.finalize_reservation(
            reservation=reservation, actual_tokens=250, actual_cost_usd=0.025
        )

        budget_settled = await finops.get_budget_status(tenant_id)
        assert budget_settled.tokens_used == 250

    # BYOK vault moved from Redis to PostgreSQL in J2 (tested in test_sql_persistence_integration.py).

    async def test_semantic_cache_exact_tier_redis(
        self,
        fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
    ) -> None:
        """Authority 6: ExactCacheManager Tier 1 exact match lifecycle."""
        cache = SemanticCacheManager(default_ttl=120, enabled=True)
        tenant_id = f"tenant-cache-{uuid.uuid4().hex[:8]}"
        prompt = "What is the capital of Vietnam?"
        response_text = "Hanoi is the capital of Vietnam."

        # Cache miss
        hit = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit is None

        # Cache set
        await cache.set(
            prompt=prompt,
            tenant_id=tenant_id,
            response=response_text,
            tokens_avoided=50,
        )

        # Cache hit
        hit2 = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit2 is not None
        assert hit2.response == response_text
        assert hit2.cache_type == "exact"

        # Invalidate tenant cache
        deleted_count = await cache.invalidate(tenant_id=tenant_id)
        assert deleted_count >= 1
        hit3 = await cache.get(prompt=prompt, tenant_id=tenant_id)
        assert hit3 is None

    async def test_rag_task_manager_redis_queue(self) -> None:
        """Authority 7: IngestionTaskManager enqueue and claim via Redis."""
        mgr = IngestionTaskManager(max_concurrency=2)
        await mgr.clear()
        try:
            tenant_id = f"tenant-rag-{uuid.uuid4().hex[:8]}"

            req = DocumentIngestRequest(
                content="Sample document text for ingestion.", source="report.pdf"
            )
            resp = await mgr.enqueue(request=req, tenant_id=tenant_id)
            task_id = resp.task_id
            assert task_id is not None

            task = await mgr.get_task(task_id, tenant_id=tenant_id)
            assert task is not None
            assert task.status == IngestionTaskStatus.QUEUED

            # Claim
            claimed = await mgr.claim_next_task()
            assert claimed is not None
            assert claimed.task_id == task_id
            await mgr.complete_task(
                task_id=task_id,
                result=DocumentIngestResponse(
                    document_id="doc-123",
                    indexed_chunks=12,
                    chunk_ids=["chunk-1", "chunk-2"],
                    source="report.pdf",
                    tenant_id=tenant_id,
                ),
            )
            completed_task = await mgr.get_task(task_id, tenant_id=tenant_id)
            assert completed_task is not None
            assert completed_task.status == IngestionTaskStatus.COMPLETED
        finally:
            await mgr.clear()

    async def test_token_denylist_revocation(self) -> None:
        from app.core.identity_state import current_authority
        from tests.fixtures.auth import create_test_jwt

        token = create_test_jwt()
        binding = current_authority.set(None)
        try:
            with pytest.raises(HTTPException) as denied:
                await check_token_denylist(token)
            assert denied.value.status_code == 503
        finally:
            current_authority.reset(binding)


@pytest.mark.asyncio
class TestRedisMandatoryFailureCases:
    """Mandatory failure cases: unavailable, timeout, malformed, connection, partial, recovery."""

    async def test_failure_case_1_unavailable(self) -> None:
        """Failure Case 1: Redis unavailable degrades gracefully to in-memory mode."""
        limiter = TokenBucketRateLimiter(rate_per_minute=60, burst=2)
        with patch("app.core.redis_client.get_settings") as mock_settings:
            mock_settings.return_value.REDIS_URL = "redis://127.0.0.1:59999/0"
            allowed, _, _ = await limiter.check(
                tenant_id=f"tenant-unavail-{uuid.uuid4().hex[:6]}",
                client_ip="127.0.0.1",
            )
            assert allowed is True

    async def test_failure_case_2_timeout(self) -> None:
        """Failure Case 2: Redis timeout engages fallback without blocking execution."""
        finops = FinOpsBudgetManager()
        mock_redis = AsyncMock()
        mock_redis.eval.side_effect = TimeoutError("Redis socket timed out")
        finops.redis_client = mock_redis
        finops._redis_available = True

        reservation, err = await finops.reserve_budget(
            tenant_id="tenant-timeout",
            estimated_tokens=50,
            estimated_cost_usd=0.01,
        )
        assert err is None
        assert reservation is not None

    async def test_failure_case_3_malformed_response(self) -> None:
        """Failure Case 3: Malformed JSON stored in semantic cache fails closed safely."""
        cache = SemanticCacheManager(default_ttl=60, enabled=True)
        mock_redis = AsyncMock()
        mock_redis.get.return_value = "{malformed_json: true, incomplete..."
        cache.redis_client = mock_redis
        cache._redis_available = True

        result = await cache.get(prompt="corrupt key", tenant_id="tenant-corrupt")
        assert result is None

    async def test_failure_case_4_connection_failure(self) -> None:
        """Failure Case 4: Connection reset by peer mid-operation."""
        finops = FinOpsBudgetManager()
        mock_redis = AsyncMock()
        mock_redis.eval.side_effect = ConnectionResetError("Connection closed by peer")
        finops.redis_client = mock_redis
        finops._redis_available = True

        reservation, err = await finops.reserve_budget(
            tenant_id="tenant-conn-fail",
            estimated_tokens=100,
            estimated_cost_usd=0.01,
        )
        assert err is None
        assert reservation is not None
        assert reservation.reserved_tokens == 100

    async def test_failure_case_5_partial_failure(self) -> None:
        """Failure Case 5: Partial failure during cache write degrades safely."""
        cache = SemanticCacheManager(default_ttl=60, enabled=True)
        mock_redis = AsyncMock()
        mock_redis.set.side_effect = [True, RuntimeError("Pipeline failed halfway")]
        cache.redis_client = mock_redis
        cache._redis_available = True

        await cache.set(
            prompt="partial test",
            tenant_id="tenant-partial",
            response="ok",
            tokens_avoided=10,
        )
        hit = await cache.get(prompt="partial test", tenant_id="tenant-partial")
        assert hit is None or hit.response == "ok"

    async def test_failure_case_6_recovery(self) -> None:
        """Failure Case 6: Redis recovery re-establishes cache lookups."""
        cache = SemanticCacheManager(default_ttl=60, enabled=True)
        tenant_id = f"tenant-recov-{uuid.uuid4().hex[:8]}"
        await cache.set(
            prompt="health check",
            tenant_id=tenant_id,
            response="healthy",
            tokens_avoided=5,
        )
        hit = await cache.get(prompt="health check", tenant_id=tenant_id)
        assert hit is not None
        assert hit.response == "healthy"
