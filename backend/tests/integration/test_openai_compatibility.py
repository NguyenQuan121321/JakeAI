"""Tests for OpenAI-compatible API routes (/v1/models and /v1/chat/completions)."""

import uuid
from typing import Any

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def get_auth_headers(
    tenant_id: str = "tenant-openai-compat", user_id: str = "user-dev-1"
) -> dict[str, str]:
    from tests.fixtures.auth import FULL_TEST_PERMISSIONS
    from tests.fixtures.auth import create_test_jwt as v1_fixture_jwt

    token = v1_fixture_jwt(
        sub=user_id,
        tenant_id=tenant_id,
        roles=["tenant_admin"],
        permissions=FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": "Bearer " + token}


def test_models_catalog_unauthenticated() -> None:
    """GET /v1/models without JWT returns 401 Unauthorized."""
    response = client.get("/v1/models")
    assert response.status_code == 401


def test_models_catalog_authenticated() -> None:
    """GET /v1/models returns standard OpenAI list with active model catalog."""
    headers = get_auth_headers()
    response = client.get("/v1/models", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["object"] == "list"
    assert isinstance(data["data"], list)
    model_ids = [m["id"] for m in data["data"]]
    assert "gemini-1.5-flash" in model_ids
    assert "gpt-4o" in model_ids
    assert "claude-3-5-sonnet" in model_ids


def test_chat_completions_root_proxy(monkeypatch) -> None:
    """POST /v1/chat/completions processes completions with OpenAI structure."""
    from unittest.mock import AsyncMock

    from app.providers.base import ProviderCacheTelemetry, UpstreamLLMResponse

    async def genuine_upstream(*args: Any, **kwargs: Any) -> UpstreamLLMResponse:
        return UpstreamLLMResponse(
            text="Q3 gross margins expanded by 240 bps YoY.",
            model="gemini-1.5-flash",
            provider="gemini",
            telemetry=ProviderCacheTelemetry(
                provider="gemini",
                model="gemini-1.5-flash",
                input_tokens=15,
                output_tokens=10,
                total_tokens=25,
            ),
        )

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_detailed",
        AsyncMock(side_effect=genuine_upstream),
    )

    headers = get_auth_headers(tenant_id="tenant-root-proxy")
    payload = {
        "model": "gemini-1.5-flash",
        "messages": [
            {"role": "system", "content": "You are a financial assistant."},
            {"role": "user", "content": "Analyze our Q3 gross margins."},
        ],
        "temperature": 0.5,
    }
    response = client.post("/v1/chat/completions", headers=headers, json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["object"] == "chat.completion"
    assert data["model"] == "gemini-1.5-flash"
    assert len(data["choices"]) > 0
    assert "content" in data["choices"][0]["message"]
    assert "usage" in data
    assert "tokens_saved" in data


def test_chat_completions_exact_caching(monkeypatch) -> None:
    """Repeated prompt to /v1/chat/completions hits Tier 1 cache with 0 prompt tokens."""
    from unittest.mock import AsyncMock

    from app.core.circuit_breaker import CircuitState
    from app.providers.base import ProviderCacheTelemetry, UpstreamLLMResponse
    from app.services.ai_gateway import get_gateway_proxy

    # Ensure circuit breaker is closed and healthy despite prior test failures
    proxy = get_gateway_proxy()
    proxy.breaker.state = CircuitState.CLOSED
    proxy.breaker.failure_count = 0

    # R-LOGIC-04: outage fallbacks are no longer cached; inject a genuine
    # upstream response so the cache population/hit lifecycle is exercised.
    async def genuine_upstream(*args: Any, **kwargs: Any) -> UpstreamLLMResponse:
        return UpstreamLLMResponse(
            text="EBIT ratio answered by the provider.",
            model="gpt-4o-mini",
            provider="openai",
            telemetry=ProviderCacheTelemetry(provider="openai", model="gpt-4o-mini"),
        )

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_detailed",
        AsyncMock(side_effect=genuine_upstream),
    )

    tenant_id = f"tenant-root-cache-{uuid.uuid4().hex[:6]}"
    headers = get_auth_headers(tenant_id=tenant_id)
    unique_prompt = f"What is our EBIT ratio for FY-{uuid.uuid4().hex}?"
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": unique_prompt}],
    }

    from app.core.config import get_settings

    monkeypatch.setenv("EXACT_CACHE_ENABLED", "true")
    get_settings.cache_clear()
    try:
        # First call: miss
        res1 = client.post("/v1/chat/completions", headers=headers, json=payload)
        assert res1.status_code == 200
        assert not res1.json()["cached"]

        # Second call: hit
        res2 = client.post("/v1/chat/completions", headers=headers, json=payload)
        assert res2.status_code == 200
        assert res2.json()["cached"] is True
        assert res2.json()["usage"]["prompt_tokens"] == 0
    finally:
        get_settings.cache_clear()
