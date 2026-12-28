"""Tenant Budget & Quota Governance Engine backed by PostgreSQL + Redis hot counters.

- PostgreSQL tenant_budgets is the authoritative Source of Truth for limits.
- PostgreSQL finops_ledger is the authoritative Source of Truth for usage:
  Redis holds ephemeral hot monthly counters and rebuilds them from SQL on miss.
- Atomic Lua reservation prevents concurrent oversubscription across workers.
- Decimal arithmetic is used for all DB cost hydration and persistence.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.core.redis_client import (
    acquire_redis_client,
    is_client_bound_to_current_loop,
    is_mock_redis_client,
)
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.session import get_db_session
from app.finops.models import TenantBudget

logger = logging.getLogger(__name__)

DEFAULT_MONTHLY_TOKEN_QUOTA = 1_000_000  # 1M tokens
DEFAULT_WARNING_THRESHOLD = 0.80  # 80%

# Atomic check-and-reserve: reads usage + limits, enforces the same hard-stop
# inequalities as check_budget (used + estimated > limit denies), and
# increments both usage counters in a single Redis round trip so concurrent
# requests cannot oversubscribe a shared budget via check-then-act interleaving.
_RESERVE_LUA = """
local tok_used = tonumber(redis.call('GET', KEYS[1]) or '0')
local dol_spent = tonumber(redis.call('GET', KEYS[2]) or '0')
local tok_limit = tonumber(redis.call('GET', KEYS[3]) or ARGV[3])
local est_tokens = tonumber(ARGV[1])
local est_cost = tonumber(ARGV[2])

if tok_used + est_tokens > tok_limit then
    return {0, tostring(tok_used), tostring(tok_limit), tostring(dol_spent), '-1'}
end

local dol_raw = redis.call('GET', KEYS[4])
if dol_raw then
    local dol_limit = tonumber(dol_raw)
    if dol_spent + est_cost > dol_limit then
        return {0, tostring(tok_used), tostring(tok_limit), tostring(dol_spent), tostring(dol_limit)}
    end
end

redis.call('INCRBY', KEYS[1], est_tokens)
redis.call('INCRBYFLOAT', KEYS[2], est_cost)
return {1, tostring(tok_used + est_tokens), tostring(tok_limit), tostring(dol_spent + est_cost), tostring(tonumber(dol_raw or '-1'))}
"""

# Replace a reservation with actual usage in one atomic step (delta can be
# negative: refunds the unused part of the reservation). The per-reservation
# marker (KEYS[3], SET NX) makes the adjustment exactly-once.
_FINALIZE_LUA = """
local applied = redis.call('SET', KEYS[3], '1', 'NX', 'EX', 86400)
if applied then
    redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
    redis.call('INCRBYFLOAT', KEYS[2], tonumber(ARGV[2]))
end
return {tostring(redis.call('GET', KEYS[1]) or '0'), tostring(redis.call('GET', KEYS[2]) or '0')}
"""


@dataclass(frozen=True)
class QuotaReservation:
    """Handle for an atomically reserved slice of a tenant's budget."""

    tenant_id: str
    period: str
    reserved_tokens: int
    reserved_cost_usd: float
    reservation_id: str = field(default_factory=lambda: uuid.uuid4().hex)


class FinOpsBudgetManager:
    """Manages and enforces tenant token quotas and USD dollar budgets."""

    def __init__(self) -> None:
        self._memory_token_limits: dict[str, int] = {}
        self._memory_dollar_limits: dict[str, float] = {}
        self._memory_warning_thresholds: dict[str, float] = {}
        self._memory_token_usage: dict[str, int] = {}
        self._memory_dollar_spent: dict[str, float] = {}
        self._memory_tokens_saved: dict[str, int] = {}
        self._finalized_reservations: set[str] = set()
        self._memory_lock = threading.Lock()
        self.redis_client: Any | None = None
        self._redis_available = True
        self._redis_retry_after: float = 0.0
        self._redis_cooldown_seconds: float = 30.0

    async def _get_redis(self) -> Any | None:
        """Lazily initialize Redis connection with bounded retry cooldown."""
        if self.redis_client is not None:
            if is_mock_redis_client(self.redis_client) or not hasattr(
                self.redis_client, "connection_pool"
            ):
                return self.redis_client
            if not is_client_bound_to_current_loop(self.redis_client):
                self.redis_client = None
            else:
                return self.redis_client
        now = time.monotonic()
        if not self._redis_available and now < self._redis_retry_after:
            return None
        client = await acquire_redis_client()
        if client is None:
            self._redis_available = False
            self._redis_retry_after = now + self._redis_cooldown_seconds
            return None
        self._redis_available = True
        self._redis_retry_after = 0.0
        self.redis_client = client
        return client

    @staticmethod
    def _get_period_key() -> str:
        """Current monthly billing period: YYYY-MM in UTC."""
        return datetime.now(UTC).strftime("%Y-%m")

    async def _load_budget_from_db(
        self, tenant_id: str
    ) -> tuple[int, Decimal, float] | None:
        """Read authoritative budget limits from PostgreSQL tenant_budgets."""
        try:
            async with get_db_session() as session:
                repo = FinOpsRepository(session)
                row = await repo.get_budget(tenant_id)
            if row is None:
                return None
            return (
                int(row.monthly_token_limit),
                Decimal(str(row.monthly_budget_usd)),
                round(int(row.soft_warn_pct) / 100.0, 4),
            )
        except Exception as exc:
            logger.debug(
                "DB budget read skipped for %s: %s", tenant_id, type(exc).__name__
            )
            return None

    async def _load_usage_from_db(
        self, tenant_id: str, period: str
    ) -> tuple[int, Decimal] | None:
        """Aggregate authoritative monthly usage from PostgreSQL finops_ledger."""
        try:
            async with get_db_session() as session:
                repo = FinOpsRepository(session)
                return await repo.aggregate_monthly_usage(tenant_id, period)
        except Exception as exc:
            logger.debug(
                "DB usage aggregate skipped for %s/%s: %s",
                tenant_id,
                period,
                type(exc).__name__,
            )
            return None

    async def _hydrate_redis_from_db(
        self, tenant_id: str, period: str, redis: Any
    ) -> None:
        """Rebuild missing Redis hot limit/usage keys from PostgreSQL source of truth."""
        if is_mock_redis_client(redis) or not hasattr(redis, "connection_pool"):
            return
        try:
            tok_key = f"finops:usage:tokens:{tenant_id}:{period}"
            dol_key = f"finops:usage:dollars:{tenant_id}:{period}"
            lim_tok_key = f"finops:limit:tokens:{tenant_id}"
            lim_dol_key = f"finops:limit:dollars:{tenant_id}"
            lim_warn_key = f"finops:limit:warn_pct:{tenant_id}"

            if await redis.get(lim_tok_key) is None:
                db_budget = await self._load_budget_from_db(tenant_id)
                if db_budget is not None:
                    tok_lim, dol_lim, warn_pct = db_budget
                    await redis.set(lim_tok_key, str(tok_lim), nx=True)
                    await redis.set(lim_dol_key, str(dol_lim), nx=True)
                    await redis.set(lim_warn_key, str(warn_pct), nx=True)

            if await redis.get(tok_key) is None:
                db_usage = await self._load_usage_from_db(tenant_id, period)
                if db_usage is not None:
                    used_tokens, used_cost = db_usage
                    await redis.set(tok_key, str(used_tokens), nx=True)
                    await redis.set(dol_key, str(used_cost), nx=True)
        except Exception as exc:
            logger.debug("Redis hydration from SQL failed: %s", type(exc).__name__)

    async def _hydrate_memory_from_db(self, tenant_id: str, period: str) -> None:
        """Populate in-memory fallback caches from PostgreSQL when uncached."""
        if tenant_id not in self._memory_token_limits:
            db_budget = await self._load_budget_from_db(tenant_id)
            if db_budget is not None:
                tok_lim, dol_lim, warn_pct = db_budget
                with self._memory_lock:
                    self._memory_token_limits.setdefault(tenant_id, tok_lim)
                    self._memory_dollar_limits.setdefault(tenant_id, float(dol_lim))
                    self._memory_warning_thresholds.setdefault(tenant_id, warn_pct)

        t_key = f"{tenant_id}:{period}"
        if t_key not in self._memory_token_usage:
            db_usage = await self._load_usage_from_db(tenant_id, period)
            if db_usage is not None:
                used_tokens, used_cost = db_usage
                with self._memory_lock:
                    self._memory_token_usage.setdefault(t_key, used_tokens)
                    self._memory_dollar_spent.setdefault(t_key, float(used_cost))

    async def get_token_quota(self, tenant_id: str) -> int:
        """Retrieve authoritative monthly token quota limit for tenant."""
        db_budget = await self._load_budget_from_db(tenant_id)
        if db_budget is not None:
            return db_budget[0]
        redis = await self._get_redis()
        if redis is not None:
            try:
                val = await redis.get(f"finops:limit:tokens:{tenant_id}")
                if val:
                    return int(val)
            except Exception as exc:
                logger.debug("Redis read token limit failed: %s", exc)
        return self._memory_token_limits.get(tenant_id, DEFAULT_MONTHLY_TOKEN_QUOTA)

    async def get_dollar_budget(self, tenant_id: str) -> float | None:
        """Retrieve authoritative monthly dollar budget ceiling for tenant in USD."""
        db_budget = await self._load_budget_from_db(tenant_id)
        if db_budget is not None:
            return float(db_budget[1])
        redis = await self._get_redis()
        if redis is not None:
            try:
                val = await redis.get(f"finops:limit:dollars:{tenant_id}")
                if val:
                    return float(val)
            except Exception as exc:
                logger.debug("Redis read dollar limit failed: %s", exc)
        return self._memory_dollar_limits.get(tenant_id)

    async def get_warning_threshold(self, tenant_id: str) -> float:
        """Retrieve soft alert warning threshold ratio (default 0.80)."""
        db_budget = await self._load_budget_from_db(tenant_id)
        if db_budget is not None:
            return db_budget[2]
        redis = await self._get_redis()
        if redis is not None:
            try:
                val = await redis.get(f"finops:limit:warn_pct:{tenant_id}")
                if val:
                    return float(val)
            except Exception as exc:
                logger.debug("Redis read warning threshold failed: %s", exc)
        return self._memory_warning_thresholds.get(tenant_id, DEFAULT_WARNING_THRESHOLD)

    async def get_tokens_used(self, tenant_id: str, period: str | None = None) -> int:
        """Retrieve current tokens consumed in the active billing period."""
        p = period or self._get_period_key()
        redis = await self._get_redis()
        if redis is not None:
            await self._hydrate_redis_from_db(tenant_id, p, redis)
            try:
                val = await redis.get(f"finops:usage:tokens:{tenant_id}:{p}")
                if val is not None:
                    return int(val)
            except Exception as exc:
                logger.debug("Redis read token usage failed: %s", exc)
        await self._hydrate_memory_from_db(tenant_id, p)
        return self._memory_token_usage.get(f"{tenant_id}:{p}", 0)

    async def get_dollars_spent(
        self, tenant_id: str, period: str | None = None
    ) -> float:
        """Retrieve current USD dollar expenditure in the active billing period."""
        p = period or self._get_period_key()
        redis = await self._get_redis()
        if redis is not None:
            await self._hydrate_redis_from_db(tenant_id, p, redis)
            try:
                val = await redis.get(f"finops:usage:dollars:{tenant_id}:{p}")
                if val is not None:
                    return float(val)
            except Exception as exc:
                logger.debug("Redis read dollar spent failed: %s", exc)
        await self._hydrate_memory_from_db(tenant_id, p)
        return self._memory_dollar_spent.get(f"{tenant_id}:{p}", 0.0)

    async def check_budget(
        self,
        tenant_id: str,
        estimated_tokens: int = 100,
        estimated_cost_usd: float = 0.0,
    ) -> tuple[bool, str | None]:
        """Pre-flight governance check before LLM execution."""
        token_limit = await self.get_token_quota(tenant_id)
        tokens_used = await self.get_tokens_used(tenant_id)
        dollar_limit = await self.get_dollar_budget(tenant_id)
        dollar_spent = await self.get_dollars_spent(tenant_id)
        warn_threshold = await self.get_warning_threshold(tenant_id)

        if tokens_used + estimated_tokens > token_limit:
            return (
                False,
                f"Monthly token quota exceeded ({tokens_used}/{token_limit} tokens). Request suspended.",
            )

        if dollar_limit is not None and (
            dollar_spent + estimated_cost_usd > dollar_limit
        ):
            return (
                False,
                f"Monthly dollar budget exceeded (${dollar_spent:.4f}/${dollar_limit:.2f} USD). Request suspended.",
            )

        token_ratio = (tokens_used / token_limit) if token_limit > 0 else 1.0
        dollar_ratio = (
            (dollar_spent / dollar_limit) if dollar_limit and dollar_limit > 0 else 0.0
        )

        if token_ratio >= warn_threshold or dollar_ratio >= warn_threshold:
            highest_pct = max(token_ratio, dollar_ratio) * 100.0
            return (
                True,
                f"Soft warning: {round(highest_pct, 1)}% of budget ceiling consumed.",
            )

        return True, None

    async def reserve_budget(
        self,
        tenant_id: str,
        estimated_tokens: int,
        estimated_cost_usd: float = 0.0,
    ) -> tuple[QuotaReservation | None, str | None]:
        """Atomically check and reserve budget before inference."""
        if estimated_tokens < 0 or estimated_cost_usd < 0:
            raise ValueError("Reservation estimates must be non-negative")

        period = self._get_period_key()
        redis = await self._get_redis()

        if redis is not None:
            await self._hydrate_redis_from_db(tenant_id, period, redis)
            try:
                result = await redis.eval(
                    _RESERVE_LUA,
                    4,
                    f"finops:usage:tokens:{tenant_id}:{period}",
                    f"finops:usage:dollars:{tenant_id}:{period}",
                    f"finops:limit:tokens:{tenant_id}",
                    f"finops:limit:dollars:{tenant_id}",
                    estimated_tokens,
                    estimated_cost_usd,
                    DEFAULT_MONTHLY_TOKEN_QUOTA,
                )
                allowed = int(result[0])
                tok_used = int(result[1])
                tok_limit = int(result[2])
                dol_spent = float(result[3])
                dol_limit_r = float(result[4])
            except Exception as exc:
                logger.warning(
                    "Redis reservation failed, falling back to memory: %s", exc
                )
                if not is_mock_redis_client(redis):
                    self.redis_client = None
                    self._redis_available = False
                    self._redis_retry_after = (
                        time.monotonic() + self._redis_cooldown_seconds
                    )
                redis = None
            else:
                if not allowed:
                    return None, self._denial_message(
                        tok_used,
                        tok_limit,
                        dol_spent,
                        dol_limit_r if dol_limit_r >= 0 else None,
                    )
                warn_threshold = await self.get_warning_threshold(tenant_id)
                return (
                    self._granted_reservation(
                        tenant_id,
                        period,
                        estimated_tokens,
                        estimated_cost_usd,
                        tok_used,
                        tok_limit,
                        dol_spent,
                        dol_limit_r if dol_limit_r >= 0 else None,
                        warn_threshold,
                    ),
                    None,
                )

        await self._hydrate_memory_from_db(tenant_id, period)
        t_key = f"{tenant_id}:{period}"
        with self._memory_lock:
            tok_limit = self._memory_token_limits.get(
                tenant_id, DEFAULT_MONTHLY_TOKEN_QUOTA
            )
            tok_used = self._memory_token_usage.get(t_key, 0)
            if tok_used + estimated_tokens > tok_limit:
                return None, self._denial_message(tok_used, tok_limit, None, None)

            dol_limit_m = self._memory_dollar_limits.get(tenant_id)
            dol_spent = self._memory_dollar_spent.get(t_key, 0.0)
            if dol_limit_m is not None and dol_spent + estimated_cost_usd > dol_limit_m:
                return None, self._denial_message(
                    tok_used, tok_limit, dol_spent, dol_limit_m
                )

            self._memory_token_usage[t_key] = tok_used + estimated_tokens
            self._memory_dollar_spent[t_key] = round(dol_spent + estimated_cost_usd, 6)

        warn_threshold = await self.get_warning_threshold(tenant_id)
        return (
            self._granted_reservation(
                tenant_id,
                period,
                estimated_tokens,
                estimated_cost_usd,
                tok_used + estimated_tokens,
                tok_limit,
                dol_spent + estimated_cost_usd,
                dol_limit_m,
                warn_threshold,
            ),
            None,
        )

    async def finalize_reservation(
        self,
        reservation: QuotaReservation,
        actual_tokens: int,
        actual_cost_usd: float,
    ) -> tuple[int, float]:
        """Replace a reservation with actual consumption exactly once."""
        if actual_tokens < 0 or actual_cost_usd < 0:
            raise ValueError("Finalized usage must be non-negative")

        delta_tokens = actual_tokens - reservation.reserved_tokens
        delta_cost = round(actual_cost_usd - reservation.reserved_cost_usd, 6)
        period = reservation.period or self._get_period_key()
        redis = await self._get_redis()

        if redis is not None:
            try:
                result = await redis.eval(
                    _FINALIZE_LUA,
                    3,
                    f"finops:usage:tokens:{reservation.tenant_id}:{period}",
                    f"finops:usage:dollars:{reservation.tenant_id}:{period}",
                    f"finops:res:finalized:{reservation.reservation_id}",
                    delta_tokens,
                    delta_cost,
                )
                return int(result[0]), float(result[1])
            except Exception as exc:
                logger.warning("Redis finalize failed, falling back to memory: %s", exc)
                if not is_mock_redis_client(redis):
                    self.redis_client = None
                    self._redis_available = False
                    self._redis_retry_after = (
                        time.monotonic() + self._redis_cooldown_seconds
                    )

        t_key = f"{reservation.tenant_id}:{period}"
        with self._memory_lock:
            if reservation.reservation_id not in self._finalized_reservations:
                self._finalized_reservations.add(reservation.reservation_id)
                new_tokens = self._memory_token_usage.get(t_key, 0) + delta_tokens
                new_dollars = round(
                    self._memory_dollar_spent.get(t_key, 0.0) + delta_cost, 6
                )
                self._memory_token_usage[t_key] = max(0, new_tokens)
                self._memory_dollar_spent[t_key] = max(0.0, new_dollars)
            return (
                self._memory_token_usage.get(t_key, 0),
                self._memory_dollar_spent.get(t_key, 0.0),
            )

    @staticmethod
    def _denial_message(
        tok_used: int,
        tok_limit: int,
        dol_spent: float | None,
        dol_limit: float | None,
    ) -> str:
        """Build the hard-stop denial message, matching check_budget wording."""
        if dol_limit is not None and dol_spent is not None:
            return (
                f"Monthly dollar budget exceeded (${dol_spent:.4f}/${dol_limit:.2f} USD). "
                "Request suspended."
            )
        return (
            f"Monthly token quota exceeded ({tok_used}/{tok_limit} tokens). "
            "Request suspended."
        )

    def _granted_reservation(
        self,
        tenant_id: str,
        period: str,
        reserved_tokens: int,
        reserved_cost_usd: float,
        tok_used: int,
        tok_limit: int,
        dol_spent: float,
        dol_limit: float | None,
        warn_threshold: float,
    ) -> QuotaReservation:
        """Build a granted reservation, logging the soft warning if thresholds crossed."""
        token_ratio = (tok_used / tok_limit) if tok_limit > 0 else 1.0
        dollar_ratio = (dol_spent / dol_limit) if dol_limit and dol_limit > 0 else 0.0
        if token_ratio >= warn_threshold or dollar_ratio >= warn_threshold:
            logger.info(
                "Soft budget warning for tenant %s: %.1f%% of ceiling consumed",
                tenant_id,
                round(max(token_ratio, dollar_ratio) * 100.0, 1),
            )
        return QuotaReservation(
            tenant_id=tenant_id,
            period=period,
            reserved_tokens=reserved_tokens,
            reserved_cost_usd=reserved_cost_usd,
        )

    async def settle_request(
        self,
        tenant_id: str,
        billed_tokens: int,
        billed_cost_usd: float,
    ) -> tuple[int, float]:
        """Atomically settle and increment token and dollar consumption post-inference."""
        if billed_tokens < 0 or billed_cost_usd < 0:
            raise ValueError("Settled usage must be non-negative")

        period = self._get_period_key()
        redis = await self._get_redis()

        if redis is not None:
            await self._hydrate_redis_from_db(tenant_id, period, redis)
            with contextlib.suppress(Exception):
                await redis.incrby(
                    f"finops:usage:tokens:{tenant_id}:{period}", billed_tokens
                )
                await redis.incrbyfloat(
                    f"finops:usage:dollars:{tenant_id}:{period}", billed_cost_usd
                )

        await self._hydrate_memory_from_db(tenant_id, period)
        t_key = f"{tenant_id}:{period}"
        with self._memory_lock:
            new_tokens = self._memory_token_usage.get(t_key, 0) + billed_tokens
            new_dollars = round(
                self._memory_dollar_spent.get(t_key, 0.0) + billed_cost_usd, 6
            )
            self._memory_token_usage[t_key] = new_tokens
            self._memory_dollar_spent[t_key] = new_dollars

        return new_tokens, new_dollars

    async def record_token_usage(self, tenant_id: str, tokens: int) -> int:
        """Increment token consumption and return total tokens used."""
        new_tokens, _ = await self.settle_request(tenant_id, tokens, 0.0)
        return new_tokens

    async def record_tokens_saved(
        self, tenant_id: str, tokens_saved: int, period: str | None = None
    ) -> int:
        """Increment tokens saved atomically in Redis or memory."""
        period_key = period or self._get_period_key()
        redis = await self._get_redis()
        if redis is not None:
            with contextlib.suppress(Exception):
                key = f"finops:tokens_saved:{tenant_id}:{period_key}"
                redis_val = await redis.incrby(key, tokens_saved)
                return int(redis_val)

        mem_key = f"{tenant_id}:{period_key}"
        mem_val: int = int(self._memory_tokens_saved.get(mem_key, 0) + tokens_saved)
        self._memory_tokens_saved[mem_key] = mem_val
        return mem_val

    async def get_tokens_saved(self, tenant_id: str, period: str | None = None) -> int:
        """Get current tokens saved for the active period from Redis or memory."""
        period_key = period or self._get_period_key()
        redis = await self._get_redis()
        if redis is not None:
            with contextlib.suppress(Exception):
                key = f"finops:tokens_saved:{tenant_id}:{period_key}"
                val = await redis.get(key)
                if val:
                    return int(val)
        mem_key = f"{tenant_id}:{period_key}"
        return int(self._memory_tokens_saved.get(mem_key, 0))

    async def set_budget(
        self,
        tenant_id: str,
        token_quota: int | None = None,
        dollar_budget_usd: float | None = None,
        warning_threshold: float | None = None,
        *,
        updated_by: str | None = None,
    ) -> TenantBudget:
        """Persist authoritative budget limits in PostgreSQL, then sync Redis."""
        soft_warn_pct = (
            max(1, min(100, round(warning_threshold * 100)))
            if warning_threshold is not None
            else None
        )
        dollar_dec = (
            Decimal(str(round(dollar_budget_usd, 8)))
            if dollar_budget_usd is not None
            else None
        )
        async with get_db_session() as session:
            repo = FinOpsRepository(session)
            saved = await repo.upsert_budget(
                tenant_id,
                monthly_token_limit=token_quota,
                monthly_budget_usd=dollar_dec,
                soft_warn_pct=soft_warn_pct,
                updated_by=updated_by,
            )

        self._memory_token_limits[tenant_id] = int(saved.monthly_token_limit)
        self._memory_dollar_limits[tenant_id] = float(saved.monthly_budget_usd)
        self._memory_warning_thresholds[tenant_id] = round(
            int(saved.soft_warn_pct) / 100.0, 4
        )

        redis = await self._get_redis()
        if redis is not None:
            with contextlib.suppress(Exception):
                await redis.set(
                    f"finops:limit:tokens:{tenant_id}", str(saved.monthly_token_limit)
                )
                await redis.set(
                    f"finops:limit:dollars:{tenant_id}", str(saved.monthly_budget_usd)
                )
                await redis.set(
                    f"finops:limit:warn_pct:{tenant_id}",
                    str(round(int(saved.soft_warn_pct) / 100.0, 4)),
                )

        return await self.get_budget_status(tenant_id)

    async def get_budget_status(
        self, tenant_id: str, period: str | None = None
    ) -> TenantBudget:
        """Retrieve full current budget and quota status object."""
        p = period or self._get_period_key()
        token_limit = await self.get_token_quota(tenant_id)
        tokens_used = await self.get_tokens_used(tenant_id, p)
        dollar_limit = await self.get_dollar_budget(tenant_id)
        dollar_spent = await self.get_dollars_spent(tenant_id, p)
        warn_threshold = await self.get_warning_threshold(tenant_id)

        tokens_remaining = max(0, token_limit - tokens_used)
        pct_tokens = (
            round((tokens_used / token_limit * 100.0), 2) if token_limit > 0 else 100.0
        )

        dollar_remaining = (
            max(0.0, round(dollar_limit - dollar_spent, 6))
            if dollar_limit is not None
            else None
        )
        pct_dollars = (
            round((dollar_spent / dollar_limit * 100.0), 2)
            if dollar_limit and dollar_limit > 0
            else None
        )

        is_suspended = (tokens_used >= token_limit) or (
            dollar_limit is not None and dollar_spent >= dollar_limit
        )

        warning: str | None = None
        if is_suspended:
            warning = "Budget ceiling reached or exceeded. Services suspended."
        elif (pct_tokens >= warn_threshold * 100) or (
            pct_dollars is not None and pct_dollars >= warn_threshold * 100
        ):
            warning = f"Approaching budget limit (>{int(warn_threshold * 100)}%)."

        return TenantBudget(
            tenant_id=tenant_id,
            period=p,
            token_quota=token_limit,
            tokens_used=tokens_used,
            tokens_remaining=tokens_remaining,
            percentage_tokens_used=pct_tokens,
            dollar_budget_usd=dollar_limit,
            dollar_spent_usd=dollar_spent,
            dollar_remaining_usd=dollar_remaining,
            percentage_dollars_used=pct_dollars,
            warning_threshold=warn_threshold,
            is_suspended=is_suspended,
            warning=warning,
        )


_budget_manager: FinOpsBudgetManager | None = None


def get_budget_manager() -> FinOpsBudgetManager:
    """Singleton getter for FinOpsBudgetManager."""
    global _budget_manager
    if _budget_manager is None:
        _budget_manager = FinOpsBudgetManager()
    return _budget_manager
