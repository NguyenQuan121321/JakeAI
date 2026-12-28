"""Unit tests for end-to-end Correlation ID propagation across JakeAI components (TASK OPS-04)."""

from unittest.mock import AsyncMock, patch

import pytest

from app.core.context import TenantContext
from app.core.security import exchange_obo_token
from app.rag.pipeline import RAGPipeline
from app.routing.router import ModelRouter, RoutingPolicy


def test_tenant_context_and_obo_token_correlation_id():
    cid = "corr-test-tenant-1234"
    ctx = TenantContext(
        tenant_id="tenant_a",
        user_id="user_1",
        roles=["developer"],
        permissions=["read"],
        correlation_id=cid,
    )
    assert ctx.correlation_id == cid
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as denied:
        exchange_obo_token(ctx)
    assert denied.value.status_code == 503


def test_router_correlation_id_propagation():
    cid = "corr-test-router-5678"
    policy = RoutingPolicy(
        requested_model="gemini-1.5-flash",
        tenant_id="tenant_a",
        correlation_id=cid,
    )
    router = ModelRouter()
    decision = router.route(policy)
    assert decision.correlation_id == cid
    data = decision.to_dict()
    assert data["correlation_id"] == cid


@pytest.mark.asyncio
async def test_llm_provider_correlation_id_propagation():
    from app.core.llm_provider import call_upstream_llm_detailed
    from app.providers.base import ProviderCacheTelemetry, UpstreamLLMResponse

    cid = "corr-test-provider-9999"

    mock_resp = UpstreamLLMResponse(
        text="Mock response",
        model="gemini-1.5-flash",
        provider="gemini",
        telemetry=ProviderCacheTelemetry(uncached_input_tokens=10),
    )

    with patch("app.core.llm_provider.get_failover_manager") as mock_failover_getter:
        mock_failover = AsyncMock()
        mock_failover.execute_with_failover = AsyncMock(return_value=mock_resp)
        mock_failover_getter.return_value = mock_failover

        resp = await call_upstream_llm_detailed(
            prompt="Test prompt",
            tenant_id="tenant_a",
            correlation_id=cid,
        )
        assert resp is not None
        assert mock_failover.execute_with_failover.call_count == 1
        call_kwargs = mock_failover.execute_with_failover.call_args.kwargs
        assert call_kwargs["request"].correlation_id == cid
        assert call_kwargs["decision"].correlation_id == cid


@pytest.mark.asyncio
async def test_rag_pipeline_correlation_id_propagation():
    pipeline = RAGPipeline()
    cid = "corr-test-rag-4321"
    # Grounded answer with correlation_id
    result = await pipeline.generate_grounded_answer(
        query="What is the status?",
        tenant_id="tenant_a",
        correlation_id=cid,
    )
    assert result.correlation_id == cid
