"""Automated Canonical Orchestrator Evaluation Test Suite (Phase J3).

Evaluates core orchestration invariants without deleted LangGraph/DAG engines:
1. Model selection & routing (no literal 'default' leak)
2. Built-in tool registry & strict schema validation
3. Safe AST calculator evaluation & injection rejection
4. Verifier tenant isolation & secret scrubbing
5. RunStatus terminal state invariants
"""

from __future__ import annotations

import pytest

from app.core.context import TenantContext
from app.orchestrator.models import RunStatus, ToolExecutionContext
from app.orchestrator.tools import create_default_tool_registry
from app.orchestrator.verifier import OrchestratorVerifier
from app.routing.router import ModelRouter, RoutingPolicy


def test_eval_model_selection_without_literal_default_leak() -> None:
    """Dynamic routing for requested_model='default' resolves to a concrete model."""
    router = ModelRouter()
    for w_class in ("financial_reasoning", "coding_context", "simple_chat", "rag"):
        policy = RoutingPolicy(requested_model="default", workload_class=w_class)
        route = router.route(policy)
        assert route.selected_model
        assert route.selected_model.lower() != "default"


def test_eval_builtin_tool_registry_and_schema_validation() -> None:
    """Default registry exposes exactly the 5 real v1.0 tools with strict schemas."""
    registry = create_default_tool_registry()
    expected = {
        "rag_search",
        "finn_iam_profile",
        "finn_iam_sessions",
        "calculator",
        "system_time",
    }
    assert {t.name for t in registry.list_tools()} == expected

    ok, err = registry.validate_args("calculator", {"expression": "10 + 20"})
    assert ok and err is None

    bad, err_bad = registry.validate_args(
        "calculator", {"expression": "10 + 20", "unexpected": True}
    )
    assert not bad and err_bad is not None


@pytest.mark.asyncio
async def test_eval_calculator_executes_and_rejects_injection() -> None:
    """Calculator computes arithmetic safely and rejects attribute/import expressions."""
    registry = create_default_tool_registry()
    ctx = ToolExecutionContext(
        tenant_context=TenantContext(
            tenant_id="tenant-eval", user_id="u1", permissions=[]
        )
    )

    ok_res = await registry.execute("calculator", {"expression": "(100 - 25) * 4"}, ctx)
    assert ok_res.success is True
    assert ok_res.output["result"] == 300

    bad_res = await registry.execute(
        "calculator", {"expression": "__import__('os').system('id')"}, ctx
    )
    assert bad_res.success is False


def test_eval_verifier_scrubs_bearer_and_isolates_tenant_chunks() -> None:
    """Verifier removes foreign-tenant citations and scrubs raw bearer tokens."""
    verifier = OrchestratorVerifier()
    secret = "eyJhbGciOiJIUzI1NiJ9.supersecret.sig"
    outcome = verifier.verify(
        final_answer=f"Answer leaked {secret}",
        tenant_id="tenant-a",
        retrieved_chunks=[
            {"source": "a.pdf", "tenant_id": "tenant-a", "snippet": "ok"},
            {"source": "b.pdf", "tenant_id": "tenant-b", "snippet": "secret"},
        ],
        bearer_token=secret,
    )
    assert secret not in outcome.sanitized_answer
    assert all(c.tenant_id == "tenant-a" for c in outcome.citations)


def test_eval_terminal_status_invariants() -> None:
    """Terminal statuses are clearly distinguished from active statuses."""
    assert RunStatus.COMPLETED.is_terminal is True
    assert RunStatus.FAILED.is_terminal is True
    assert RunStatus.CANCELLED.is_terminal is True
    assert RunStatus.PENDING.is_terminal is False
    assert RunStatus.RUNNING.is_terminal is False
