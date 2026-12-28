"""Unit tests verifying Qdrant api_key wiring and bounded reconnect cooldowns."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.finops.budget import FinOpsBudgetManager
from app.optimizer import semantic_cache as sc_mod
from app.optimizer.semantic_cache import SemanticCacheManager
from app.rag.embedding import TestOnlyFakeEmbeddingProvider
from app.rag.vector_store import QdrantVectorStore

if TYPE_CHECKING:
    import pytest


async def test_qdrant_vector_store_passes_api_key_and_recovers_after_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: list[dict[str, Any]] = []
    attempts = 0

    def fake_client_factory(**kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        captured_kwargs.append(kwargs)
        client = AsyncMock()
        if attempts == 1:
            client.collection_exists.side_effect = ConnectionError("transient blip")
        else:
            client.collection_exists.return_value = True
            client.get_collection.return_value = MagicMock(
                config=MagicMock(params=MagicMock(vectors=MagicMock(size=384)))
            )
        return client

    monkeypatch.setenv("QDRANT_API_KEY", "qdrant-synthetic-api-key")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        provider = TestOnlyFakeEmbeddingProvider(dimension=384)
        store = QdrantVectorStore(embedding_provider=provider)
        fake_now = 100.0
        monkeypatch.setattr(time, "monotonic", lambda: fake_now)

        with patch("qdrant_client.AsyncQdrantClient", side_effect=fake_client_factory):
            assert await store._get_client() is None
            assert captured_kwargs[0]["api_key"] == "qdrant-synthetic-api-key"
            assert store._is_qdrant_available is False

            # Inside cooldown window: no reconnect attempt.
            fake_now = 110.0
            assert await store._get_client() is None
            assert attempts == 1

            # After cooldown window expires: reconnects cleanly.
            fake_now = 131.0
            recovered = await store._get_client()
            assert recovered is not None
            assert attempts == 2
            assert store._is_qdrant_available is True
    finally:
        get_settings.cache_clear()


async def test_semantic_cache_passes_qdrant_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: list[dict[str, Any]] = []

    def fake_client_factory(**kwargs: Any) -> Any:
        captured_kwargs.append(kwargs)
        client = AsyncMock()
        client.collection_exists.return_value = True
        client.get_collection.return_value = MagicMock(
            config=MagicMock(params=MagicMock(vectors=MagicMock(size=384)))
        )
        return client

    monkeypatch.setenv("QDRANT_API_KEY", "qdrant-cache-key")
    monkeypatch.setattr(sc_mod, "_qdrant_global_available", True)
    monkeypatch.setattr(sc_mod, "_qdrant_global_retry_after", 0.0)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        mgr = SemanticCacheManager(
            embedding_provider=TestOnlyFakeEmbeddingProvider(dimension=384)
        )
        with patch("qdrant_client.AsyncQdrantClient", side_effect=fake_client_factory):
            client = await mgr._get_qdrant()
            assert client is not None
            assert captured_kwargs[0]["api_key"] == "qdrant-cache-key"
    finally:
        get_settings.cache_clear()


async def test_finops_budget_manager_recovers_redis_after_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = FinOpsBudgetManager()
    fake_now = 200.0
    monkeypatch.setattr(time, "monotonic", lambda: fake_now)
    acquire = AsyncMock(side_effect=[None, AsyncMock()])

    with patch("app.finops.budget.acquire_redis_client", acquire):
        assert await mgr._get_redis() is None
        assert mgr._redis_available is False
        assert acquire.await_count == 1

        # Inside cooldown: skipped.
        fake_now = 210.0
        assert await mgr._get_redis() is None
        assert acquire.await_count == 1

        # After cooldown: retries and reconnects.
        fake_now = 231.0
        client = await mgr._get_redis()
        assert client is not None
        assert mgr._redis_available is True
        assert acquire.await_count == 2
