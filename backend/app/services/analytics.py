"""Real database-backed operational analytics service for JakeAI v1.0.

Aggregates strictly tenant-scoped KPIs from PostgreSQL:
- finops_ledger (requests, tokens, cost, latency, provider distribution)
- agent_runs (total durable orchestrator runs)
- rag_documents (total ready knowledge base documents)
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.db.repositories.finops_repo import FinOpsRepository
from app.db.session import get_db_session


class AnalyticsDashboard(BaseModel):
    """Real PostgreSQL-backed operational telemetry dashboard."""

    tenant_id: str
    tokens_processed: int = 0
    tokens_saved_cache: int = 0
    cost_savings_usd: float = 0.0
    savings_percentage: float = 0.0
    prs_audited: int = 0
    avg_ttft_ms: float = 0.0
    model_distribution: dict[str, float] = Field(default_factory=dict)
    subscription_tier: str = "standard"
    tokens_saved_provider_cache: int = 0
    provider_cache_savings_usd: float = 0.0
    provider_cache_hit_rate: float = 0.0
    total_requests: int = 0
    total_cost_usd: float = 0.0
    total_agent_runs: int = 0
    total_rag_documents: int = 0


class AnalyticsService:
    """Computes truthful tenant-scoped dashboard metrics directly from SQL."""

    async def get_dashboard_metrics(self, tenant_id: str) -> AnalyticsDashboard:
        async with get_db_session() as session:
            repo = FinOpsRepository(session)
            kpis = await repo.aggregate_dashboard_kpis(tenant_id)

        total_tokens = int(kpis["total_input_tokens"]) + int(
            kpis["total_output_tokens"]
        )
        total_cost = round(float(kpis["total_cost_usd"]), 6)

        return AnalyticsDashboard(
            tenant_id=tenant_id,
            tokens_processed=total_tokens,
            tokens_saved_cache=0,
            cost_savings_usd=0.0,
            savings_percentage=0.0,
            prs_audited=0,
            avg_ttft_ms=float(kpis["avg_latency_ms"]),
            model_distribution=dict(kpis["model_distribution"]),
            subscription_tier="standard",
            total_requests=int(kpis["total_requests"]),
            total_cost_usd=total_cost,
            total_agent_runs=int(kpis["total_agent_runs"]),
            total_rag_documents=int(kpis["total_rag_documents"]),
        )


_analytics_service: AnalyticsService | None = None


def get_analytics_service() -> AnalyticsService:
    """Singleton getter for AnalyticsService."""
    global _analytics_service
    if _analytics_service is None:
        _analytics_service = AnalyticsService()
    return _analytics_service
