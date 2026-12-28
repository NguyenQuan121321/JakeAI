"""Architecture invariant tests for JakeAI v1.0 single canonical orchestrator."""

from __future__ import annotations

from app.core.context import TenantContext
from app.orchestrator import (
    Orchestrator,
    OrchestratorVerifier,
    RunManager,
    ToolRegistry,
    get_orchestrator,
    get_run_manager,
    get_tool_registry,
)
from app.routing.router import ModelRouter, RoutingPolicy


class TestArchitectureInvariants:
    def test_single_canonical_orchestrator_and_manager(self) -> None:
        assert isinstance(get_orchestrator(), Orchestrator)
        assert isinstance(get_run_manager(), RunManager)

    def test_single_model_router_authority(self) -> None:
        decision = ModelRouter().route(
            RoutingPolicy(
                requested_model="default",
                tenant_id="tenant-sec",
                workload_class="general",
                cost_aware_routing=True,
            )
        )
        assert decision.selected_model is not None
        assert decision.selected_provider is not None

    def test_single_tool_registry_has_exact_five_real_tools(self) -> None:
        registry = get_tool_registry()
        assert isinstance(registry, ToolRegistry)
        names = {t.name for t in registry.list_tools()}
        assert names == {
            "rag_search",
            "finn_iam_profile",
            "finn_iam_sessions",
            "calculator",
            "system_time",
        }

        unpriv = {
            t.name for t in registry.discover(TenantContext(tenant_id="t", user_id="u"))
        }
        assert unpriv == {"calculator", "system_time"}

    def test_verifier_drops_foreign_tenant_chunks(self) -> None:
        outcome = OrchestratorVerifier.verify(
            final_answer="Summary",
            tenant_id="tenant-a",
            retrieved_chunks=[
                {
                    "chunk_id": "c1",
                    "tenant_id": "tenant-b",
                    "content": "secret",
                    "score": 0.9,
                }
            ],
        )
        assert outcome.tenant_violation_detected is True
        assert outcome.citations == []
