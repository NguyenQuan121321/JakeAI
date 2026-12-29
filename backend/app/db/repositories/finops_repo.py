"""Repository for tenant_budgets and finops_ledger tables."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite

from app.db.models import (
    AgentRunModel,
    FinOpsLedgerModel,
    RAGDocumentModel,
    TenantBudgetModel,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _period_bounds(period: str) -> tuple[datetime, datetime]:
    """Return inclusive start and exclusive end UTC datetimes for YYYY-MM."""
    year_str, month_str = period.split("-", 1)
    year, month = int(year_str), int(month_str)
    start = datetime(year, month, 1, tzinfo=UTC)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(year, month + 1, 1, tzinfo=UTC)
    return start, end


class FinOpsRepository:
    """Tenant-scoped SQL persistence for budgets, immutable ledger, and dashboard KPIs."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_budget(self, tenant_id: str) -> TenantBudgetModel | None:
        """Fetch authoritative budget record for tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(TenantBudgetModel).where(TenantBudgetModel.tenant_id == tenant_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def upsert_budget(
        self,
        tenant_id: str,
        *,
        monthly_token_limit: int | None = None,
        monthly_budget_usd: Decimal | None = None,
        soft_warn_pct: int | None = None,
        updated_by: str | None = None,
    ) -> TenantBudgetModel:
        """Create or update authoritative tenant budget limits in SQL."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        now = datetime.now(UTC)
        existing = await self.get_budget(tenant_id)
        if existing is None:
            row = TenantBudgetModel(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                monthly_token_limit=(
                    int(monthly_token_limit)
                    if monthly_token_limit is not None
                    else 1_000_000
                ),
                monthly_budget_usd=(
                    monthly_budget_usd
                    if monthly_budget_usd is not None
                    else Decimal("25.00000000")
                ),
                soft_warn_pct=(int(soft_warn_pct) if soft_warn_pct is not None else 80),
                updated_by=updated_by,
                created_at=now,
                updated_at=now,
            )
            self.session.add(row)
            await self.session.commit()
            await self.session.refresh(row)
            return row

        if monthly_token_limit is not None:
            existing.monthly_token_limit = int(monthly_token_limit)
        if monthly_budget_usd is not None:
            existing.monthly_budget_usd = monthly_budget_usd
        if soft_warn_pct is not None:
            existing.soft_warn_pct = int(soft_warn_pct)
        if updated_by is not None:
            existing.updated_by = updated_by
        existing.updated_at = now
        await self.session.commit()
        await self.session.refresh(existing)
        return existing

    async def insert_ledger_entry(
        self,
        tenant_id: str,
        *,
        user_id: str,
        idempotency_key: str,
        provider: str,
        model: str,
        source: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal,
        latency_ms: int = 0,
        request_id: str | None = None,
        run_id: uuid.UUID | None = None,
        conversation_id: uuid.UUID | None = None,
        created_at: datetime | None = None,
    ) -> bool:
        """Insert an immutable ledger entry with ON CONFLICT DO NOTHING idempotency.

        Returns True when inserted, False when ignored as a duplicate idempotency_key.
        """
        if not tenant_id:
            raise ValueError("tenant_id is required")
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "user_id": user_id or "system",
            "idempotency_key": idempotency_key,
            "run_id": run_id,
            "conversation_id": conversation_id,
            "provider": provider[:32],
            "model": model[:128],
            "source": source,
            "input_tokens": max(0, int(input_tokens)),
            "output_tokens": max(0, int(output_tokens)),
            "cost_usd": max(Decimal("0"), cost_usd),
            "latency_ms": max(0, int(latency_ms)),
            "request_id": request_id[:64] if request_id else None,
            "created_at": created_at or datetime.now(UTC),
        }
        dialect_name = self.session.get_bind().dialect.name
        stmt: Any
        if dialect_name == "postgresql":
            stmt = (
                postgresql.insert(FinOpsLedgerModel)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
            )
        else:
            stmt = (
                sqlite.insert(FinOpsLedgerModel)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
            )
        result = await self.session.execute(stmt)
        await self.session.commit()
        return int(getattr(result, "rowcount", 0) or 0) == 1

    async def list_ledger_entries(
        self,
        tenant_id: str,
        *,
        period: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[FinOpsLedgerModel]:
        """List immutable ledger rows for tenant_id ordered newest-first."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(FinOpsLedgerModel).where(FinOpsLedgerModel.tenant_id == tenant_id)
        if period:
            start, end = _period_bounds(period)
            stmt = stmt.where(
                FinOpsLedgerModel.created_at >= start,
                FinOpsLedgerModel.created_at < end,
            )
        stmt = (
            stmt.order_by(FinOpsLedgerModel.created_at.desc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 500)))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def aggregate_monthly_usage(
        self, tenant_id: str, period: str
    ) -> tuple[int, Decimal]:
        """Return (total_tokens, total_cost_usd) for tenant_id within YYYY-MM."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        start, end = _period_bounds(period)
        stmt = select(
            func.coalesce(
                func.sum(
                    FinOpsLedgerModel.input_tokens + FinOpsLedgerModel.output_tokens
                ),
                0,
            ),
            func.coalesce(func.sum(FinOpsLedgerModel.cost_usd), 0),
        ).where(
            FinOpsLedgerModel.tenant_id == tenant_id,
            FinOpsLedgerModel.created_at >= start,
            FinOpsLedgerModel.created_at < end,
        )
        row = (await self.session.execute(stmt)).one()
        total_tokens = int(row[0] or 0)
        total_cost = Decimal(str(row[1] or "0"))
        return total_tokens, total_cost

    async def aggregate_dashboard_kpis(self, tenant_id: str) -> dict[str, Any]:
        """Aggregate real operational KPIs from finops_ledger, agent_runs, and rag_documents."""
        if not tenant_id:
            raise ValueError("tenant_id is required")

        ledger_stmt = select(
            func.count(FinOpsLedgerModel.id),
            func.coalesce(func.sum(FinOpsLedgerModel.input_tokens), 0),
            func.coalesce(func.sum(FinOpsLedgerModel.output_tokens), 0),
            func.coalesce(func.sum(FinOpsLedgerModel.cost_usd), 0),
            func.coalesce(func.avg(FinOpsLedgerModel.latency_ms), 0),
        ).where(FinOpsLedgerModel.tenant_id == tenant_id)
        l_row = (await self.session.execute(ledger_stmt)).one()

        provider_stmt = (
            select(
                FinOpsLedgerModel.provider,
                func.count(FinOpsLedgerModel.id),
            )
            .where(FinOpsLedgerModel.tenant_id == tenant_id)
            .group_by(FinOpsLedgerModel.provider)
        )
        provider_rows = (await self.session.execute(provider_stmt)).all()
        total_tx = sum(int(count) for _, count in provider_rows)
        model_distribution = (
            {
                str(provider): round((int(count) / total_tx) * 100.0, 2)
                for provider, count in sorted(
                    provider_rows, key=lambda item: str(item[0])
                )
            }
            if total_tx > 0
            else {}
        )

        runs_count_stmt = select(func.count(AgentRunModel.id)).where(
            AgentRunModel.tenant_id == tenant_id
        )
        total_agent_runs = int(
            (await self.session.execute(runs_count_stmt)).scalar() or 0
        )

        docs_count_stmt = select(func.count(RAGDocumentModel.id)).where(
            RAGDocumentModel.tenant_id == tenant_id,
            RAGDocumentModel.status == "ready",
        )
        total_rag_docs = int(
            (await self.session.execute(docs_count_stmt)).scalar() or 0
        )

        return {
            "total_requests": int(l_row[0] or 0),
            "total_input_tokens": int(l_row[1] or 0),
            "total_output_tokens": int(l_row[2] or 0),
            "total_cost_usd": Decimal(str(l_row[3] or "0")),
            "avg_latency_ms": round(float(l_row[4] or 0.0), 2),
            "model_distribution": model_distribution,
            "total_agent_runs": total_agent_runs,
            "total_rag_documents": total_rag_docs,
        }
