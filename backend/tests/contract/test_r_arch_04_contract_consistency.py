"""R-ARCH-04 — Contract Consistency Regression Test Suite (v1.0 Orchestrator).

Verifies:
1. Canonical orchestrator DTOs isolate mutable defaults and enforce safe repr on secrets.
2. SSE streaming endpoints include standard headers with tenant and correlation tracking.
3. ProviderRequest and adapters accept and normalize string / dict response_format consistently.
4. Agent router exposes /runs listing and excludes removed approval/metrics routes.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.context import TenantContext
from app.core.sse import streaming_sse_headers
from app.orchestrator.models import (
    OrchestratorEvent,
    RunRequest,
    RunStatus,
    RunSummary,
    StepSummary,
    ToolCallRecord,
    ToolExecutionContext,
)
from app.providers.base import ProviderRequest
from app.providers.openai_compatible import (
    DeepSeekAdapter,
    GroqAdapter,
    LocalModelAdapter,
    OpenAIAdapter,
    OpenRouterAdapter,
)


def test_orchestrator_models_isolate_mutable_defaults() -> None:
    """Mutable collection fields on orchestrator DTOs must not leak across instances."""
    r1 = RunSummary(
        run_id="r1",
        task_id="t1",
        tenant_id="ten-1",
        owner_user_id="u1",
        user_id="u1",
        title="Run 1",
        prompt="hello",
        status=RunStatus.PENDING,
        created_at="2026-01-01T00:00:00Z",
    )
    r2 = RunSummary(
        run_id="r2",
        task_id="t2",
        tenant_id="ten-1",
        owner_user_id="u1",
        user_id="u1",
        title="Run 2",
        prompt="world",
        status=RunStatus.PENDING,
        created_at="2026-01-01T00:00:00Z",
    )
    r1.steps.append(
        StepSummary(
            id="s1",
            step_index=0,
            kind="tool_call",
            status="completed",
            created_at="2026-01-01T00:00:00Z",
        )
    )
    assert r2.steps == []

    t1 = ToolCallRecord(
        step=1, tool="calculator", status="completed", args={"expression": "1+1"}
    )
    t2 = ToolCallRecord(step=2, tool="system_time", status="completed")
    t1.args["extra"] = 1
    assert t2.args == {}

    req = RunRequest(prompt="hi")
    assert req.messages == []


def test_tool_execution_context_hides_bearer_token_in_repr() -> None:
    """Raw bearer_token must never appear in ToolExecutionContext repr."""
    secret = "eyJhbGciOiJIUzI1NiJ9.supersecret.signature"
    ctx = ToolExecutionContext(
        tenant_context=TenantContext(tenant_id="ten-1", user_id="u1"),
        bearer_token=secret,
    )
    assert secret not in repr(ctx)
    assert secret not in str(ctx)


def test_orchestrator_event_sse_format() -> None:
    """OrchestratorEvent formats valid SSE event/data frames."""
    ev = OrchestratorEvent(event="status", data={"stage": "thinking"})
    rendered = ev.to_sse()
    assert rendered.startswith("event: status\n")
    assert "data: " in rendered
    assert rendered.endswith("\n\n")


def test_agent_router_exposes_runs_and_excludes_removed_routes() -> None:
    """Agent router exposes /runs and drops /approvals and /metrics."""
    from app.api.v1.endpoints.agent import router

    paths = {getattr(r, "path", "") for r in router.routes}
    assert "/runs" in paths
    assert "/metrics" not in paths
    assert "/approvals/pending" not in paths


def test_streaming_sse_headers_contract() -> None:
    """streaming_sse_headers produces standard headers with tenant and correlation tracking."""
    ctx = TenantContext(
        tenant_id="tenant-acme", correlation_id="corr-777", user_id="u-42"
    )
    headers = streaming_sse_headers(ctx)
    assert headers["Cache-Control"] == "no-cache"
    assert headers["Connection"] == "keep-alive"
    assert headers["X-Accel-Buffering"] == "no"
    assert headers["X-Tenant-ID"] == "tenant-acme"
    assert headers["X-Correlation-ID"] == "corr-777"


def test_provider_request_accepts_str_and_dict_response_format() -> None:
    """ProviderRequest.response_format accepts str, dict, and None."""
    req_str = ProviderRequest(
        model="gpt-4o",
        prompt="Output json",
        response_format="json_object",
    )
    assert req_str.response_format == "json_object"

    req_dict = ProviderRequest(
        model="gpt-4o",
        prompt="Output json",
        response_format={"type": "json_schema", "json_schema": {"name": "test"}},
    )
    assert isinstance(req_dict.response_format, dict)

    req_none = ProviderRequest(
        model="gpt-4o",
        prompt="Output plain",
    )
    assert req_none.response_format is None


@pytest.mark.parametrize(
    "adapter_cls",
    [OpenAIAdapter, DeepSeekAdapter, LocalModelAdapter, GroqAdapter, OpenRouterAdapter],
)
def test_provider_adapters_normalize_string_response_format(adapter_cls: Any) -> None:
    """Provider adapters normalize string response_format='json_object' into dict."""
    adapter = adapter_cls()
    req = ProviderRequest(
        model="gpt-4o",
        prompt="Generate data",
        response_format="json_object",
    )
    _, payload = adapter._prepare_payload(req, stream=False)
    assert "response_format" in payload
    assert payload["response_format"] == {"type": "json_object"}

    dict_fmt = {"type": "json_schema", "schema": {"type": "object"}}
    req_dict = ProviderRequest(
        model="gpt-4o",
        prompt="Generate data",
        response_format=dict_fmt,
    )
    _, payload_dict = adapter._prepare_payload(req_dict, stream=False)
    assert payload_dict["response_format"] == dict_fmt
