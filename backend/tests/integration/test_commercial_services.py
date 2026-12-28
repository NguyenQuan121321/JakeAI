"""Unit and integration tests for AI Gateway, PayOS Billing, and Analytics Dashboard."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.core.context import TenantContext
from app.main import app
from app.services.ai_gateway import (
    GatewayChatRequest,
    GatewayInferenceProxy,
    QuotaManager,
)
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt


@pytest.fixture
def auth_headers() -> dict[str, str]:
    context = TenantContext(
        tenant_id="tenant-commercial-test",
        user_id="user-comm-789",
        roles=["admin"],
        scopes=["chat:write", "gateway:use"],
        permissions=["quotas:write", "billing:read"],
    )
    token = create_test_jwt(
        sub=context.user_id,
        tenant_id=context.tenant_id,
        roles=["tenant_admin"],
        permissions=FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_quota_manager_lifecycle():
    """Verify quota tracking, soft alerting at 80%, and hard suspension at 100%."""
    quota_mgr = QuotaManager()
    tenant_id = "tenant-quota-lifecycle"

    # Set quota to 1000 tokens
    await quota_mgr.set_quota_limit(tenant_id, 1000)
    assert await quota_mgr.get_quota_limit(tenant_id) == 1000

    # Initial usage
    allowed, warning = await quota_mgr.check_quota(tenant_id)
    assert allowed is True
    assert warning is None

    # Record 850 tokens (85% - soft alert)
    await quota_mgr.record_usage(tenant_id, 500, 350)
    allowed, warning = await quota_mgr.check_quota(tenant_id)
    assert allowed is True
    assert warning is not None
    assert "85.0%" in warning

    # Record another 200 tokens (105% - hard suspension)
    await quota_mgr.record_usage(tenant_id, 100, 100)
    allowed, err = await quota_mgr.check_quota(tenant_id)
    assert allowed is False
    assert "exceeded" in err

    # Status check
    status = await quota_mgr.get_status(tenant_id)
    assert status.is_suspended is True
    assert status.tokens_used == 1050


@pytest.mark.asyncio
async def test_gateway_inference_proxy_caching(monkeypatch):
    """Verify inference proxy caches responses via Tier 1 exact match cache."""
    from unittest.mock import AsyncMock

    from app.providers.base import ProviderCacheTelemetry, UpstreamLLMResponse

    # R-LOGIC-04: outage fallbacks are no longer cached, so inject a genuine
    # upstream response for the cache population/hit lifecycle.
    async def genuine_upstream(*args, **kwargs) -> UpstreamLLMResponse:
        return UpstreamLLMResponse(
            text="The capital of Vietnam is Hanoi.",
            model="gemini-1.5-flash",
            provider="gemini",
            telemetry=ProviderCacheTelemetry(
                provider="gemini", model="gemini-1.5-flash"
            ),
        )

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_detailed",
        AsyncMock(side_effect=genuine_upstream),
    )

    monkeypatch.setenv("EXACT_CACHE_ENABLED", "true")
    get_settings.cache_clear()
    try:
        quota_mgr = QuotaManager()
        proxy = GatewayInferenceProxy(quota_mgr)
        tenant_id = "tenant-proxy-caching"
        await quota_mgr.set_quota_limit(tenant_id, 100_000)

        req = GatewayChatRequest(
            model="gemini-1.5-flash",
            messages=[{"role": "user", "content": "What is the capital of Vietnam?"}],
        )

        # 1. First execution - cache MISS
        res1 = await proxy.chat_completions(tenant_id, req)
        assert res1.cached is False
        assert res1.usage["total_tokens"] > 0
        assert (
            "Hanoi" in res1.choices[0]["message"]["content"]
            or "Vietnam" in res1.choices[0]["message"]["content"]
        )

        # 2. Second execution - cache HIT
        res2 = await proxy.chat_completions(tenant_id, req)
        assert res2.cached is True
        assert res2.tokens_saved > 0
        assert res2.usage["total_tokens"] == 0
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_commercial_api_endpoints(
    auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    """Verify REST endpoints for Gateway proxy, quotas, and SQL-backed analytics."""
    from unittest.mock import AsyncMock

    from app.providers.base import ProviderCacheTelemetry, UpstreamLLMResponse

    async def genuine_upstream(*args, **kwargs) -> UpstreamLLMResponse:
        return UpstreamLLMResponse(
            text="Microservices split applications into small independent services.",
            model="gemini-1.5-flash",
            provider="gemini",
            telemetry=ProviderCacheTelemetry(
                provider="gemini",
                model="gemini-1.5-flash",
                input_tokens=10,
                output_tokens=12,
                total_tokens=22,
            ),
        )

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_detailed",
        AsyncMock(side_effect=genuine_upstream),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Gateway Chat Completion
        chat_res = await client.post(
            "/api/v1/gateway/chat/completions",
            json={
                "model": "gemini-1.5-flash",
                "messages": [
                    {"role": "user", "content": "Explain microservices in 1 sentence."}
                ],
            },
            headers=auth_headers,
        )
        assert chat_res.status_code == 200
        data = chat_res.json()
        assert "choices" in data

        # 2. Get Quota Status
        quota_res = await client.get("/api/v1/gateway/quotas", headers=auth_headers)
        assert quota_res.status_code == 200
        assert "quota_limit" in quota_res.json()

        # 3. Update Quota
        update_res = await client.post(
            "/api/v1/gateway/quotas",
            json={"new_limit": 5_000_000},
            headers=auth_headers,
        )
        assert update_res.status_code == 200
        assert update_res.json()["quota_limit"] == 5_000_000

        # 4. Get Analytics Dashboard (DB-backed KPIs replacing billing service)
        dash_res = await client.get("/api/v1/analytics/dashboard", headers=auth_headers)
        assert dash_res.status_code == 200
        dash_data = dash_res.json()
        assert "tokens_processed" in dash_data
        assert "avg_ttft_ms" in dash_data
        assert "cost_savings_usd" in dash_data
