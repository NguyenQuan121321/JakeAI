"""TEST-05 / SEC-010 — Fail-Closed Invariants Regression Test Suite (v1.0)."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.context import TenantContext
from app.main import app
from app.optimizer.bpe_tokenizer import BPETokenizer, ContextBudgetExceededError
from app.orchestrator import OrchestratorVerifier, ToolPolicyEngine, ToolRegistry
from app.providers.base import (
    LLMProvider,
    ModelCapabilities,
    ModelCapabilityCatalog,
    ProviderRequest,
    ProviderResponse,
)
from app.providers.errors import ErrorCategory, ProviderAuthenticationError
from app.rag.context_envelope import ContextEnvelopeBuilder
from app.rag.models import DocumentChunk
from app.routing.failover import FailoverConfig, FailoverManager
from app.routing.router import RoutingDecision


def test_fail_closed_verifier_rejects_foreign_tenant_chunk() -> None:
    outcome = OrchestratorVerifier.verify(
        final_answer="Summary",
        tenant_id="tenant-victim",
        retrieved_chunks=[
            {
                "chunk_id": "chk-foreign",
                "tenant_id": "tenant-attacker",
                "content": "secret",
                "score": 0.9,
            }
        ],
    )
    assert outcome.tenant_violation_detected is True
    assert outcome.citations == []


def test_fail_closed_context_envelope_drops_foreign_tenant_data() -> None:
    builder = ContextEnvelopeBuilder()
    foreign_chunk = DocumentChunk(
        chunk_id="chunk-foreign-001",
        document_id="doc-foreign-001",
        tenant_id="tenant-competitor",
        content="Confidential acquisition price: $450M.",
        chunk_index=0,
    )
    envelope = builder.assemble(
        system_instructions="You are an assistant.",
        retrieved_evidence=[foreign_chunk],
        user_query="What is the acquisition price?",
        tenant_id="tenant-subscriber",
    )
    assert "$450M" not in envelope.serialized_prompt
    assert "tenant-competitor" not in envelope.serialized_prompt


def test_fail_closed_unregistered_tool_and_missing_permissions() -> None:
    ctx = TenantContext(tenant_id="t1", user_id="u1", roles=["admin"], permissions=[])
    assert ToolPolicyEngine.evaluate(None, {}, ctx).allowed is False
    valid, err = ToolRegistry().validate_args("unregistered_tool", {})
    assert valid is None
    assert err is not None and "not found" in err.lower()


class _FailingAdapter(LLMProvider):
    def __init__(self, provider_name: str) -> None:
        self.provider_name = provider_name

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilityCatalog.get(model, provider=self.provider_name)

    async def complete(
        self, request: ProviderRequest, client: Any = None
    ) -> ProviderResponse:
        raise ProviderAuthenticationError(
            message=f"No {self.provider_name} API key configured",
            provider=self.provider_name,
            status_code=401,
        )

    async def stream(self, request: ProviderRequest, client: Any = None) -> Any:
        raise NotImplementedError


@pytest.mark.asyncio
async def test_fail_closed_missing_byok_blocks_inference_without_mocking() -> None:
    from app.providers.registry import ProviderRegistry

    registry = ProviderRegistry()
    registry.register("openai", _FailingAdapter("openai"))
    failover = FailoverManager(
        config=FailoverConfig(max_retries_per_provider=0, max_total_attempts=1)
    )
    failover.registry = registry

    req = ProviderRequest(
        prompt="Execute task", model="gpt-4o", tenant_id="tenant-no-keys"
    )
    decision = RoutingDecision(
        selected_provider="openai",
        selected_model="gpt-4o",
        estimated_cost=0.01,
        reasoning="Test routing",
        fallback_chain=[],
    )

    async def _zero_credentials(tenant: str, provider: str) -> str | None:
        return None

    with pytest.raises(ProviderAuthenticationError) as exc_info:
        await failover.execute_with_failover(
            request=req,
            decision=decision,
            credential_resolver=_zero_credentials,
        )
    assert exc_info.value.category == ErrorCategory.AUTHENTICATION


def test_fail_closed_context_budget_exceeded() -> None:
    builder = ContextEnvelopeBuilder()
    with pytest.raises(ContextBudgetExceededError):
        builder.assemble(
            system_instructions="You are an AI assistant. " * 50,
            user_query="Hello",
            tenant_id="tenant-budget",
            max_tokens=10,
        )
    with pytest.raises(ContextBudgetExceededError):
        BPETokenizer().enforce_context_budget(
            raw_tokens=5000, optimized_tokens=4200, budget=4000, raise_on_exceed=True
        )


@pytest.mark.asyncio
async def test_fail_closed_http_endpoints_reject_empty_authorization() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/api/v1/byok/keys")).status_code == 401
        assert (
            await client.get("/api/v1/byok/keys", headers={"Authorization": ""})
        ).status_code == 401
        assert (
            await client.get(
                "/api/v1/byok/keys", headers={"Authorization": "Basic dXNlcjpwYXNz"}
            )
        ).status_code == 401
