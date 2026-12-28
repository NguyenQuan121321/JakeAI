"""PostgreSQL-backed immutable FinOps Transaction Ledger.

- PostgreSQL finops_ledger is the single durable source of truth.
- Idempotency via UNIQUE (tenant_id, idempotency_key) + ON CONFLICT DO NOTHING.
- Decimal precision for all monetary values and UTC TIMESTAMPTZ timestamps.
- Bounded in-memory OrderedDict caches optional attribution details for the
  active process only; ledger reads fall back cleanly to SQL rows after restart.
"""

from __future__ import annotations

import logging
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.db.repositories.finops_repo import FinOpsRepository
from app.db.session import get_db_session
from app.finops.budget import get_budget_manager
from app.finops.models import (
    FinOpsRecord,
    FinOpsSummary,
    ReconciliationReport,
    ReconciliationStatus,
    SavingsAttribution,
)

logger = logging.getLogger(__name__)

_VALID_SOURCES = frozenset({"chat", "gateway", "agent", "rag", "embedding"})


def _resolve_source(record: FinOpsRecord) -> str:
    meta_source = str(record.metadata.get("source") or "").lower().strip()
    if meta_source in _VALID_SOURCES:
        return meta_source
    route = str(record.metadata.get("route") or "").lower()
    if "chat" in route:
        return "chat"
    if "agent" in route:
        return "agent"
    if "rag" in route:
        return "rag"
    if "embed" in route:
        return "embedding"
    return "gateway"


def _parse_optional_uuid(raw: Any) -> uuid.UUID | None:
    if isinstance(raw, uuid.UUID):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return uuid.UUID(raw)
        except ValueError:
            return None
    return None


class FinOpsLedger:
    """Durable multi-tenant FinOps transaction ledger backed by PostgreSQL."""

    def __init__(self, max_records_per_tenant: int = 10_000) -> None:
        self.max_records_per_tenant = max_records_per_tenant
        # Small bounded cache of rich attribution metadata for active process only.
        self._detail_cache: OrderedDict[tuple[str, str], FinOpsRecord] = OrderedDict()
        self._detail_cache_limit = 1000

    def _sanitize_record(self, record: FinOpsRecord) -> FinOpsRecord:
        """Ensure no secrets or authorization credentials exist in metadata."""
        clean_meta = {}
        for k, v in record.metadata.items():
            k_lower = k.lower()
            if any(s in k_lower for s in ("key", "token", "auth", "secret", "bearer")):
                continue
            clean_meta[k] = v
        record.metadata = clean_meta
        return record

    def _cache_detail(self, record: FinOpsRecord) -> None:
        key = (record.tenant_id, record.request_id)
        self._detail_cache[key] = record
        self._detail_cache.move_to_end(key)
        while len(self._detail_cache) > self._detail_cache_limit:
            self._detail_cache.popitem(last=False)

    @staticmethod
    def _row_to_record(row: Any) -> FinOpsRecord:
        cost_float = float(row.cost_usd)
        total_input = int(row.input_tokens)
        out_tokens = int(row.output_tokens)
        return FinOpsRecord(
            request_id=row.request_id or row.idempotency_key,
            tenant_id=row.tenant_id,
            provider=row.provider,
            model=row.model,
            timestamp=row.created_at.timestamp(),
            estimated_local_tokens=total_input + out_tokens,
            raw_tokens=total_input,
            optimized_tokens=total_input,
            physical_tokens_removed=0,
            cached_tokens=0,
            uncached_tokens=total_input,
            output_tokens=out_tokens,
            provider_reported_total=total_input + out_tokens,
            baseline_cost_usd=cost_float,
            estimated_cost_usd=cost_float,
            actual_billed_cost_usd=cost_float,
            effective_cost_usd=cost_float,
            total_savings_usd=0.0,
            savings_percentage=0.0,
            savings_attribution=SavingsAttribution(),
            reconciliation_status=ReconciliationStatus.AUTHORITATIVE,
            is_cache_hit=(row.provider == "jakeai_cache"),
            cache_type="exact" if row.provider == "jakeai_cache" else "none",
            metadata={
                "source": row.source,
                "user_id": row.user_id,
                "latency_ms": int(row.latency_ms),
            },
        )

    async def record(
        self,
        record: FinOpsRecord,
        *,
        user_id: str | None = None,
        idempotency_key: str | None = None,
        latency_ms: int | None = None,
    ) -> FinOpsRecord:
        """Persist a sanitized accounting record idempotently in PostgreSQL."""
        clean_record = self._sanitize_record(record)
        idem_key = (idempotency_key or clean_record.request_id)[:128]
        actor = (
            user_id or str(clean_record.metadata.get("user_id") or "") or "system"
        )[:64]
        raw_latency = (
            latency_ms
            if latency_ms is not None
            else clean_record.metadata.get("latency_ms", 0)
        )
        safe_latency = max(0, int(float(raw_latency or 0)))
        input_tokens = max(0, int(clean_record.optimized_tokens))
        output_tokens = max(0, int(clean_record.output_tokens))
        cost_decimal = Decimal(str(round(max(0.0, clean_record.effective_cost_usd), 8)))
        created_at = datetime.fromtimestamp(clean_record.timestamp, tz=UTC)

        async with get_db_session() as session:
            repo = FinOpsRepository(session)
            inserted = await repo.insert_ledger_entry(
                clean_record.tenant_id,
                user_id=actor,
                idempotency_key=idem_key,
                provider=clean_record.provider,
                model=clean_record.model,
                source=_resolve_source(clean_record),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_decimal,
                latency_ms=safe_latency,
                request_id=clean_record.request_id,
                run_id=_parse_optional_uuid(clean_record.metadata.get("run_id")),
                conversation_id=_parse_optional_uuid(
                    clean_record.metadata.get("conversation_id")
                ),
                created_at=created_at,
            )

        if inserted:
            self._cache_detail(clean_record)
        return clean_record

    async def get_records(
        self,
        tenant_id: str,
        period: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[FinOpsRecord]:
        """Retrieve paginated transaction records strictly scoped to tenant."""
        async with get_db_session() as session:
            repo = FinOpsRepository(session)
            rows = await repo.list_ledger_entries(
                tenant_id, period=period, limit=limit, offset=offset
            )

        results: list[FinOpsRecord] = []
        for row in rows:
            req_id = row.request_id or row.idempotency_key
            cached = self._detail_cache.get((tenant_id, req_id))
            if cached is not None:
                results.append(cached)
            else:
                results.append(self._row_to_record(row))
        return results

    async def get_summary(
        self,
        tenant_id: str,
        period: str | None = None,
    ) -> FinOpsSummary:
        """Compute aggregated FinOps summary and savings attribution for tenant."""
        p = period or datetime.now(UTC).strftime("%Y-%m")
        period_records = await self.get_records(tenant_id, period=p, limit=500)

        total_reqs = len(period_records)
        reconciled_count = sum(
            1
            for r in period_records
            if r.reconciliation_status == ReconciliationStatus.AUTHORITATIVE
        )
        reconciliation_rate = (
            round((reconciled_count / total_reqs * 100.0), 2)
            if total_reqs > 0
            else 100.0
        )

        total_raw = sum(r.raw_tokens for r in period_records)
        total_opt = sum(r.optimized_tokens for r in period_records)
        total_pruned = sum(r.physical_tokens_removed for r in period_records)
        total_cached = sum(r.cached_tokens for r in period_records)
        total_uncached = sum(r.uncached_tokens for r in period_records)
        total_output = sum(r.output_tokens for r in period_records)

        total_baseline_cost = float(
            sum(
                (Decimal(str(r.baseline_cost_usd)) for r in period_records),
                Decimal("0"),
            )
        )
        total_actual_cost = float(
            sum(
                (Decimal(str(r.effective_cost_usd)) for r in period_records),
                Decimal("0"),
            )
        )
        total_baseline_cost = round(total_baseline_cost, 6)
        total_actual_cost = round(total_actual_cost, 6)
        total_savings = round(max(0.0, total_baseline_cost - total_actual_cost), 6)

        overall_savings_pct = (
            round((total_savings / total_baseline_cost * 100.0), 2)
            if total_baseline_cost > 0.0
            else 0.0
        )

        # Non-overlapping savings attribution sum
        cache_hit_sum = round(
            sum(r.savings_attribution.cache_hit_usd for r in period_records), 6
        )
        physical_sum = round(
            sum(r.savings_attribution.physical_reduction_usd for r in period_records), 6
        )
        prov_cache_sum = round(
            sum(r.savings_attribution.provider_cache_usd for r in period_records), 6
        )
        routing_sum = round(
            sum(r.savings_attribution.model_routing_usd for r in period_records), 6
        )
        avoided_sum = round(
            sum(r.savings_attribution.avoided_retries_usd for r in period_records), 6
        )

        attribution_total = round(
            cache_hit_sum
            + physical_sum
            + max(0.0, prov_cache_sum)
            + routing_sum
            + avoided_sum,
            6,
        )

        budget_mgr = get_budget_manager()
        budget_status = await budget_mgr.get_budget_status(tenant_id, p)

        return FinOpsSummary(
            tenant_id=tenant_id,
            period=p,
            total_requests=total_reqs,
            reconciled_requests=reconciled_count,
            reconciliation_rate=reconciliation_rate,
            total_raw_tokens=total_raw,
            total_optimized_tokens=total_opt,
            total_physical_tokens_removed=total_pruned,
            total_cached_tokens=total_cached,
            total_uncached_tokens=total_uncached,
            total_output_tokens=total_output,
            total_baseline_cost_usd=total_baseline_cost,
            total_actual_cost_usd=total_actual_cost,
            total_savings_usd=total_savings,
            overall_savings_percentage=overall_savings_pct,
            savings_attribution=SavingsAttribution(
                cache_hit_usd=cache_hit_sum,
                physical_reduction_usd=physical_sum,
                provider_cache_usd=prov_cache_sum,
                model_routing_usd=routing_sum,
                avoided_retries_usd=avoided_sum,
                total_savings_usd=attribution_total,
            ),
            budget_status=budget_status,
        )

    async def get_reconciliation_report(
        self,
        tenant_id: str,
        period: str | None = None,
    ) -> ReconciliationReport:
        """Compute variance report between local estimates and provider authoritative reports."""
        p = period or datetime.now(UTC).strftime("%Y-%m")
        period_records = await self.get_records(tenant_id, period=p, limit=500)

        reconciled = [
            r
            for r in period_records
            if r.reconciliation_status == ReconciliationStatus.AUTHORITATIVE
        ]
        estimated_only = [
            r
            for r in period_records
            if r.reconciliation_status != ReconciliationStatus.AUTHORITATIVE
        ]

        net_token_var = sum(r.variance_tokens or 0 for r in reconciled)
        net_cost_var = round(sum(r.variance_cost_usd or 0.0 for r in reconciled), 6)

        var_pcts = []
        anomalies = 0
        for r in reconciled:
            est = max(1, r.estimated_local_tokens)
            diff = abs(r.variance_tokens or 0)
            pct = (diff / est) * 100.0
            var_pcts.append(pct)
            if pct > 25.0:
                anomalies += 1

        avg_var_pct = round(sum(var_pcts) / len(var_pcts), 2) if var_pcts else 0.0

        return ReconciliationReport(
            tenant_id=tenant_id,
            period=p,
            total_reconciled=len(reconciled),
            total_estimated_only=len(estimated_only),
            net_token_variance=net_token_var,
            net_cost_variance_usd=net_cost_var,
            avg_token_variance_pct=avg_var_pct,
            anomalous_requests_count=anomalies,
        )


_ledger: FinOpsLedger | None = None


def get_finops_ledger() -> FinOpsLedger:
    """Singleton getter for FinOpsLedger."""
    global _ledger
    if _ledger is None:
        _ledger = FinOpsLedger()
    return _ledger
