"""Automated VietQR / PayOS Billing & Real-Time Analytics Dashboard service.

Handles payment webhooks, HMAC-SHA256 signature verification, instant tier
provisioning, token quota expansion, and real-time operational analytics telemetry.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from typing import Any, TypedDict

from pydantic import BaseModel

from app.core.config import get_settings
from app.finops.budget import get_budget_manager
from app.finops.service import get_finops_service
from app.services.ai_gateway import get_quota_manager

logger = logging.getLogger(__name__)


class TierConfig(TypedDict):
    name: str
    monthly_quota: int
    features: list[str]


TIER_CONFIGS: dict[str, TierConfig] = {
    "free": {
        "name": "Free Tier",
        "monthly_quota": 500_000,
        "features": ["Standard AI Chat", "Basic Heuristic RRF"],
    },
    "pro": {
        "name": "Pro Developer",
        "monthly_quota": 5_000_000,
        "features": [
            "All Free Features",
            "Priority AI Gateway Proxy",
            "Tier 1 & Tier 2 Caching",
            "White-label Widget Embedding",
            "Circuit Breaker Multi-Provider Fallback",
        ],
    },
    "starter": {
        "name": "Starter Pro",
        "monthly_quota": 5_000_000,
        "features": ["All Free Features", "DevOps Codebase Bot", "BYOK Support"],
    },
    "enterprise": {
        "name": "Enterprise Scale",
        "monthly_quota": 50_000_000,
        "features": [
            "All Starter Features",
            "Unlimited PR Audits",
            "Priority AI Gateway Proxy",
            "PayOS Automated Billing",
        ],
    },
}


class SubscriptionInfo(BaseModel):
    """Active subscription status for a tenant."""

    tenant_id: str
    tier: str
    plan_name: str
    monthly_quota: int
    features: list[str]
    is_active: bool
    expires_at: int | None


class AnalyticsDashboard(BaseModel):
    """Telemetry metrics dashboard visualizing token efficiency and performance."""

    tenant_id: str
    tokens_processed: int
    tokens_saved_cache: int
    cost_savings_usd: float
    savings_percentage: float
    prs_audited: int
    avg_ttft_ms: float
    model_distribution: dict[str, float]
    subscription_tier: str
    tokens_saved_provider_cache: int = 0
    provider_cache_savings_usd: float = 0.0
    provider_cache_hit_rate: float = 0.0


class PayOSBillingService:
    """Processes VietQR / PayOS webhook transactions and provisions subscriptions."""

    def __init__(self) -> None:
        self._subscriptions: dict[str, dict[str, Any]] = {}
        self._prs_audited_count: dict[str, int] = {}

    @staticmethod
    def verify_signature(
        data: dict[str, Any], signature: str, checksum_key: str | None = None
    ) -> bool:
        """Verify HMAC-SHA256 signature of PayOS webhook data.

        Sorts keys alphabetically and calculates HMAC digest.
        """
        settings = get_settings()
        key = (checksum_key or settings.PAYOS_CHECKSUM_KEY).encode("utf-8")

        # PayOS signs sorted key-value pairs
        sorted_keys = sorted(data.keys())
        sign_string = "&".join(
            f"{k}={data[k]}" for k in sorted_keys if k != "signature"
        )

        expected_sig = hmac.new(
            key, sign_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        return hmac.compare_digest(expected_sig, signature)

    async def process_payment_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Process verified payment notification and activate tier."""
        data = payload.get("data", payload)
        amount = int(data.get("amount", 0))
        description = str(data.get("description", ""))
        order_code = data.get("orderCode", 0)

        # Extract tenant_id from description (e.g. "JAKEAI tenant-123 enterprise")
        tenant_id = "default-tenant"
        for part in description.split():
            if part.startswith("tenant-") or part.startswith("org-"):
                tenant_id = part
                break

        # Tier decision based on amount (VND or equivalent)
        if amount >= 2_000_000:
            target_tier = "enterprise"
        elif amount >= 149_000:
            target_tier = "pro"
        else:
            target_tier = "free"

        config = TIER_CONFIGS[target_tier]
        await get_budget_manager().set_budget(
            tenant_id, token_quota=config["monthly_quota"]
        )
        quota_mgr = get_quota_manager()
        await quota_mgr.set_quota_limit(tenant_id, config["monthly_quota"])

        now_ts = int(time.time())
        expires_at = now_ts + (30 * 24 * 3600)  # 30 days renewal

        self._subscriptions[tenant_id] = {
            "tier": target_tier,
            "plan_name": config["name"],
            "monthly_quota": config["monthly_quota"],
            "features": config["features"],
            "is_active": True,
            "expires_at": expires_at,
            "last_order_code": order_code,
        }

        return {
            "status": "success",
            "tenant_id": tenant_id,
            "tier": target_tier,
            "allocated_quota": config["monthly_quota"],
            "order_code": order_code,
            "message": f"Successfully activated {config['name']} for tenant {tenant_id}",
        }

    def get_subscription(self, tenant_id: str) -> SubscriptionInfo:
        """Retrieve active subscription information for a tenant."""
        sub = self._subscriptions.get(tenant_id)
        if sub is None:
            default_cfg = TIER_CONFIGS["free"]
            return SubscriptionInfo(
                tenant_id=tenant_id,
                tier="free",
                plan_name=default_cfg["name"],
                monthly_quota=default_cfg["monthly_quota"],
                features=default_cfg["features"],
                is_active=True,
                expires_at=None,
            )

        return SubscriptionInfo(
            tenant_id=tenant_id,
            tier=str(sub["tier"]),
            plan_name=str(sub["plan_name"]),
            monthly_quota=int(sub["monthly_quota"]),
            features=list(sub["features"]),
            is_active=bool(sub["is_active"]),
            expires_at=sub["expires_at"],
        )

    def record_pr_audit(self, tenant_id: str) -> None:
        """Increment count of PRs audited for telemetry."""
        self._prs_audited_count[tenant_id] = (
            self._prs_audited_count.get(tenant_id, 0) + 1
        )

    async def get_dashboard_metrics(self, tenant_id: str) -> AnalyticsDashboard:
        """Compute truthful operational metrics from real FinOps records only."""
        finops_svc = get_finops_service()
        summary = await finops_svc.get_summary(tenant_id)

        if summary.total_requests > 0:
            total_tokens = summary.total_raw_tokens + summary.total_output_tokens
            tokens_saved = (
                summary.total_physical_tokens_removed + summary.total_cached_tokens
            )
            cost_savings = summary.total_savings_usd
            savings_pct = summary.overall_savings_percentage
            prov_cached = summary.total_cached_tokens
            prov_saved_usd = summary.savings_attribution.provider_cache_usd
            prov_hit_rate = round(
                (summary.reconciled_requests / summary.total_requests * 100.0), 1
            )
            txs = finops_svc.get_transactions(tenant_id=tenant_id, limit=500)
            provider_counts: dict[str, int] = {}
            for tx in txs:
                key = tx.provider or "unknown"
                provider_counts[key] = provider_counts.get(key, 0) + 1
            total_tx = sum(provider_counts.values())
            model_distribution = (
                {
                    prov: round((count / total_tx) * 100.0, 2)
                    for prov, count in sorted(provider_counts.items())
                }
                if total_tx > 0
                else {}
            )
            latencies = [
                float(tx.metadata["latency_ms"])
                for tx in txs
                if isinstance(tx.metadata, dict)
                and isinstance(tx.metadata.get("latency_ms"), (int, float))
            ]
            avg_ttft_ms = (
                round(sum(latencies) / len(latencies), 2) if latencies else 0.0
            )
        else:
            total_tokens = 0
            tokens_saved = 0
            cost_savings = 0.0
            savings_pct = 0.0
            prov_cached = 0
            prov_saved_usd = 0.0
            prov_hit_rate = 0.0
            model_distribution = {}
            avg_ttft_ms = 0.0

        sub_info = self.get_subscription(tenant_id)
        prs_count = self._prs_audited_count.get(tenant_id, 0)

        return AnalyticsDashboard(
            tenant_id=tenant_id,
            tokens_processed=total_tokens,
            tokens_saved_cache=tokens_saved,
            cost_savings_usd=cost_savings,
            savings_percentage=savings_pct,
            prs_audited=prs_count,
            avg_ttft_ms=avg_ttft_ms,
            model_distribution=model_distribution,
            subscription_tier=sub_info.tier,
            tokens_saved_provider_cache=prov_cached,
            provider_cache_savings_usd=prov_saved_usd,
            provider_cache_hit_rate=prov_hit_rate,
        )


_billing_service: PayOSBillingService | None = None


def get_billing_service() -> PayOSBillingService:
    """Singleton getter for PayOSBillingService."""
    global _billing_service
    if _billing_service is None:
        _billing_service = PayOSBillingService()
    return _billing_service
