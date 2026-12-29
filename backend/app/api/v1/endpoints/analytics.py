"""Real-Time Operational Analytics Dashboard REST API endpoints."""

from typing import Any

from fastapi import APIRouter, Depends

from app.core.context import TenantContext
from app.core.security import get_current_tenant
from app.services.analytics import AnalyticsDashboard, get_analytics_service
from app.telemetry.metrics import MetricsSnapshot, metrics

router = APIRouter()


@router.get("/dashboard", response_model=AnalyticsDashboard)
async def get_analytics_dashboard(
    context: TenantContext = Depends(get_current_tenant),
) -> Any:
    """Retrieve real PostgreSQL-backed operational KPIs across FinOps, Agent, and RAG."""
    analytics_svc = get_analytics_service()
    return await analytics_svc.get_dashboard_metrics(context.tenant_id)


@router.get("/metrics", response_model=MetricsSnapshot)
async def get_runtime_metrics(
    _context: TenantContext = Depends(get_current_tenant),
) -> Any:
    """Retrieve fine-grained runtime platform telemetry and operational metrics."""
    return metrics.get_snapshot()
