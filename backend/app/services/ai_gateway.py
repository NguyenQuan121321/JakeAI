"""AI Gateway as a Service.

Cost-optimizing reverse proxy providing:
1. Tier 1 SHA-256 Redis exact match caching (sub-millisecond, 0-token cost).
2. Per-tenant token budget quotas with soft alerting (80%) and hard suspension (100%).
3. Multi-provider circuit-breaker fallback.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

from pydantic import BaseModel, Field

from app.core.circuit_breaker import CircuitBreaker, CircuitBreakerOpenException
from app.core.llm_provider import (
    UpstreamLLMResponse,
    call_upstream_llm_detailed,
    call_upstream_llm_stream_chunks,
)
from app.core.redis_client import (
    acquire_redis_client,
    is_client_bound_to_current_loop,
    is_mock_redis_client,
)
from app.finops.budget import FinOpsBudgetManager, QuotaReservation, get_budget_manager
from app.finops.pricing import calculate_baseline_cost
from app.finops.service import get_finops_service
from app.optimizer.context_optimizer import get_context_optimizer
from app.optimizer.semantic_cache import get_semantic_cache_manager
from app.optimizer.token_accounting import TokenAccounting
from app.optimizer.token_pruner import estimate_tokens
from app.optimizer.two_zone_compiler import get_two_zone_compiler
from app.providers.base import ChatMessage
from app.providers.errors import ProviderUnavailableError
from app.providers.registry import get_provider_registry

logger = logging.getLogger(__name__)

DEFAULT_MONTHLY_QUOTA = 1_000_000  # 1M tokens default quota


class QuotaStatus(BaseModel):
    """Current tenant quota consumption and status."""

    tenant_id: str
    quota_limit: int
    tokens_used: int
    tokens_remaining: int
    percentage_used: float
    is_suspended: bool
    warning: str | None


class GatewayChatRequest(BaseModel):
    """OpenAI-compatible chat completions proxy request."""

    model: str = Field(default="gemini-1.5-flash", description="Target model name")
    messages: list[ChatMessage] = Field(
        ..., min_length=1, description="List of messages"
    )
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1)
    stream: bool = Field(
        default=False,
        description="Whether to stream back partial progress via Server-Sent Events",
    )
    tools: list[dict[str, Any]] | None = Field(
        default=None, description="Optional tools/functions schema"
    )
    response_format: dict[str, Any] | str | None = Field(
        default=None, description="Optional response format (e.g. JSON mode / schema)"
    )


class GatewayChatResponse(BaseModel):
    """OpenAI-compatible chat completion response with JakeAI caching metadata."""

    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[dict[str, Any]]
    usage: dict[str, int]
    cached: bool
    tokens_saved: int
    reduction_percentage: float = 0.0
    provider_cache: dict[str, Any] | None = None


class QuotaManager:
    """Compatibility facade delegating all quota and budget authority to FinOpsBudgetManager.

    Established under WORK-03 as part of unified quota authority governance.
    """

    def __init__(self, budget_manager: FinOpsBudgetManager | None = None) -> None:
        self._budget_manager = budget_manager
        self._memory_usage: dict[str, int] = {}
        self._redis_available = True
        self._redis_retry_after: float = 0.0
        # Own binary-mode client. Deliberately NOT stored via the redis_client
        # property: that property writes through to the shared text-mode
        # FinOpsBudgetManager, and injecting a bytes-returning client there
        # breaks the budget manager's str-typed reads (R-ARCH-03 fix).
        self._redis_client: Any | None = None

    def _get_manager(self) -> FinOpsBudgetManager:
        if self._budget_manager is not None:
            return self._budget_manager
        return get_budget_manager()

    @property
    def redis_client(self) -> Any | None:
        return self._get_manager().redis_client

    @redis_client.setter
    def redis_client(self, value: Any | None) -> None:
        self._get_manager().redis_client = value

    @staticmethod
    def _get_period_key() -> str:
        return time.strftime("%Y-%m")

    async def _get_redis(self) -> Any | None:
        """Lazily initialize Redis connection with fast ping check and cooldown."""
        if self._redis_client is not None:
            if is_mock_redis_client(self._redis_client):
                return self._redis_client
            if not is_client_bound_to_current_loop(self._redis_client):
                self._redis_client = None
            else:
                return self._redis_client
        if self.redis_client is not None:
            if is_mock_redis_client(
                self.redis_client
            ) or is_client_bound_to_current_loop(self.redis_client):
                # Reuse the shared budget manager's already-connected text-mode client.
                return self.redis_client
            self.redis_client = None
        now = time.time()
        if not self._redis_available and now < self._redis_retry_after:
            return None
        client = await acquire_redis_client(
            decode_responses=False, connect_timeout=1.0, socket_timeout=1.0
        )
        if client is None:
            logger.debug("QuotaManager Redis unavailable")
            self._redis_available = False
            self._redis_retry_after = now + 30.0
            return None
        self._redis_available = True
        self._redis_client = client
        return client

    async def get_quota_limit(self, tenant_id: str) -> int:
        """Retrieve quota limit for a tenant."""
        return await self._get_manager().get_token_quota(tenant_id)

    async def set_quota_limit(self, tenant_id: str, new_limit: int) -> int:
        """Set or update quota limit for a tenant."""
        await self._get_manager().set_budget(tenant_id, token_quota=new_limit)
        return new_limit

    async def get_tokens_used(self, tenant_id: str) -> int:
        """Get current token usage for the active period."""
        return await self._get_manager().get_tokens_used(tenant_id)

    async def check_quota(
        self, tenant_id: str, estimated_tokens: int = 100
    ) -> tuple[bool, str | None]:
        """Advisory quota check without reserving usage.

        Prefer reserve_budget() on inference paths: it combines the hard-stop
        check with an atomic usage reservation, closing the check-then-act
        race that lets concurrent requests oversubscribe a shared budget.
        """
        allowed, message = await self._get_manager().check_budget(
            tenant_id, estimated_tokens=estimated_tokens
        )
        return allowed, message

    async def reserve_budget(
        self,
        tenant_id: str,
        estimated_tokens: int,
        estimated_cost_usd: float = 0.0,
    ) -> tuple[QuotaReservation | None, str | None]:
        """Atomically reserve quota before inference (R-LOGIC-03).

        Returns (reservation, None) on success or (None, denial_message) when
        the tenant's token quota or dollar budget hard stop triggers.
        """
        return await self._get_manager().reserve_budget(
            tenant_id,
            estimated_tokens=estimated_tokens,
            estimated_cost_usd=estimated_cost_usd,
        )

    async def finalize_reservation(
        self,
        reservation: QuotaReservation,
        actual_tokens: int,
        actual_cost_usd: float,
    ) -> tuple[int, float]:
        """Replace a reservation with actual consumption (refunds the unused share)."""
        return await self._get_manager().finalize_reservation(
            reservation,
            actual_tokens=actual_tokens,
            actual_cost_usd=actual_cost_usd,
        )

    async def record_usage(
        self, tenant_id: str, prompt_tokens: int, completion_tokens: int
    ) -> int:
        """Increment token consumption atomically in FinOps ledger."""
        total = prompt_tokens + completion_tokens
        new_tokens, _ = await self._get_manager().settle_request(tenant_id, total, 0.0)
        return new_tokens

    async def record_tokens_saved(self, tenant_id: str, tokens_saved: int) -> int:
        """Increment tokens saved atomically in FinOps ledger and Redis/memory cache."""
        redis = await self._get_redis()
        period = self._get_period_key()
        if redis is not None:
            try:
                key = f"gateway:tokens_saved:{tenant_id}:{period}"
                new_val = await redis.incrby(key, tokens_saved)
                with contextlib.suppress(Exception):
                    await self._get_manager().record_tokens_saved(
                        tenant_id, tokens_saved
                    )
                return int(new_val)
            except Exception as exc:
                logger.debug("Redis incrby tokens_saved failed (%s)", exc)

        mem_key = f"tokens_saved:{tenant_id}:{period}"
        self._memory_usage[mem_key] = self._memory_usage.get(mem_key, 0) + tokens_saved
        with contextlib.suppress(Exception):
            await self._get_manager().record_tokens_saved(tenant_id, tokens_saved)
        return self._memory_usage[mem_key]

    async def get_tokens_saved(self, tenant_id: str) -> int:
        """Get current tokens saved for the active period from Redis, memory, or FinOps ledger."""
        redis = await self._get_redis()
        period = self._get_period_key()
        if redis is not None:
            try:
                val = await redis.get(f"gateway:tokens_saved:{tenant_id}:{period}")
                if val:
                    return int(val)
            except Exception as exc:
                logger.debug("Redis read tokens_saved failed (%s)", exc)
        mem_key = f"tokens_saved:{tenant_id}:{period}"
        if mem_key in self._memory_usage:
            return self._memory_usage[mem_key]
        return await self._get_manager().get_tokens_saved(tenant_id)

    async def get_status(self, tenant_id: str) -> QuotaStatus:
        """Return full quota status object for a tenant."""
        status = await self._get_manager().get_budget_status(tenant_id)
        return QuotaStatus(
            tenant_id=tenant_id,
            quota_limit=status.token_quota,
            tokens_used=status.tokens_used,
            tokens_remaining=status.tokens_remaining,
            percentage_used=status.percentage_tokens_used,
            is_suspended=status.is_suspended,
            warning=status.warning,
        )


def _message_to_cache_dict(m: ChatMessage) -> dict[str, Any]:
    """Convert a chat message to its cache-identity representation.

    W-COST-03: the cache identity must include every generation-relevant
    message field (role, content, name, tool_call_id, tool_calls); dropping
    tool-call structure makes structurally different conversations collide
    on the same exact cache key.
    """
    msg_dict: dict[str, Any] = {"role": m.role, "content": m.content or ""}
    if m.name:
        msg_dict["name"] = m.name
    if m.tool_call_id:
        msg_dict["tool_call_id"] = m.tool_call_id
    if m.tool_calls:
        msg_dict["tool_calls"] = m.tool_calls
    return msg_dict


class GatewayInferenceProxy:
    """Reverse proxy executing inference with exact caching and quota governance."""

    def __init__(self, quota_manager: QuotaManager | None = None) -> None:
        self.quota_mgr = quota_manager or QuotaManager()
        self.cache_mgr = get_semantic_cache_manager()
        self.breaker = CircuitBreaker(
            name="ai_gateway_proxy",
            failure_threshold=3,
            recovery_timeout_seconds=10.0,
        )

    async def chat_completions(
        self,
        tenant_id: str,
        request: GatewayChatRequest,
        correlation_id: str | None = None,
        user_id: str = "system",
    ) -> GatewayChatResponse:
        """Execute chat completion with optional Tier-1 exact cache and quota governance."""
        start_t = time.perf_counter()
        raw_input_tokens = TokenAccounting.calculate_envelope_tokens(
            messages=request.messages,
            tools=request.tools,
            model=request.model,
        )
        est_cost_usd = calculate_baseline_cost(
            model=request.model,
            raw_input_tokens=raw_input_tokens,
            output_tokens=request.max_tokens,
        )
        reservation, deny_msg = await self.quota_mgr.reserve_budget(
            tenant_id,
            estimated_tokens=raw_input_tokens + request.max_tokens,
            estimated_cost_usd=est_cost_usd,
        )
        if reservation is None:
            raise ValueError(deny_msg or "Token budget quota exceeded")

        last_user_msg = (
            next(
                (
                    m.content
                    for m in reversed(request.messages)
                    if m.role == "user" and m.content
                ),
                "",
            )
            or ""
        )

        system_instructions = "\n".join(
            m.content or "" for m in request.messages if m.role == "system"
        )
        messages_as_dicts: list[dict[str, Any]] = [
            _message_to_cache_dict(m) for m in request.messages
        ]
        generation_params = {
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        provider = get_provider_registry().resolve_provider_name_for_model(
            request.model
        )

        # Tier 1 Exact Match Cache (opt-in via EXACT_CACHE_ENABLED)
        cache_entry = await self.cache_mgr.get(
            last_user_msg,
            tenant_id=tenant_id,
            model=request.model,
            provider=provider,
            system_instructions=system_instructions,
            messages=messages_as_dicts,
            tools=request.tools,
            response_format=request.response_format,
            generation_params=generation_params,
            exact_only=True,
        )
        now_ts = int(time.time())

        if cache_entry is not None:
            from app.guardrails import GuardrailsEngine
            from app.telemetry.metrics import metrics

            sanitized_cached, cache_leaked = (
                GuardrailsEngine.inspect_and_sanitize_output(
                    cache_entry.response, tenant_id
                )
            )
            if cache_leaked:
                await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
                metrics.record_security_incident("OUTPUT_DATA_LEAKAGE", tenant_id)
                raise RuntimeError(
                    "Output blocked due to security data leakage policy violation."
                )

            est_completion = max(1, estimate_tokens(cache_entry.response))
            req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
            record = TokenAccounting.record_transaction(
                request_id=req_id,
                tenant_id=tenant_id,
                model=request.model,
                raw_input_tokens=raw_input_tokens,
                optimized_input_tokens=0,
                completion_tokens=est_completion,
                cache_hit=True,
                cache_type=cache_entry.cache_type or "exact",
            )
            await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
            await self.quota_mgr.record_tokens_saved(tenant_id, record.tokens_saved)
            with contextlib.suppress(Exception):
                await get_finops_service().record_cache_hit(
                    request_id=req_id,
                    tenant_id=tenant_id,
                    model=request.model,
                    raw_tokens=record.raw_input_tokens,
                    output_tokens=est_completion,
                    cache_type=cache_entry.cache_type or "exact",
                    metadata={
                        "source": "gateway",
                        "user_id": user_id,
                        "latency_ms": int((time.perf_counter() - start_t) * 1000.0),
                    },
                )
            return GatewayChatResponse(
                id=req_id,
                created=now_ts,
                model=request.model,
                choices=[
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": sanitized_cached,
                        },
                        "finish_reason": "stop",
                    }
                ],
                usage={
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                },
                cached=True,
                tokens_saved=record.tokens_saved,
                reduction_percentage=record.reduction_percentage,
            )

        # Context Optimization on dynamic input
        optimizer = get_context_optimizer()
        optimized_result = optimizer.optimize_dynamic_context(
            dynamic_context=last_user_msg,
            user_query=last_user_msg,
        )
        effective_query = optimized_result.content or last_user_msg

        compiler = get_two_zone_compiler()
        compiled = compiler.partition_messages(request.messages)
        if effective_query and effective_query != last_user_msg:
            compiled = compiler.compile(
                system_instruction=compiled.static_prefix,
                user_query=effective_query,
                prompt_version=compiled.version,
                tenant_id=tenant_id,
            )

        messages_to_send: list[ChatMessage] = []
        found_last_user = False
        for m in reversed(request.messages):
            if not found_last_user and m.role == "user" and effective_query:
                messages_to_send.append(
                    ChatMessage(
                        role=m.role,
                        content=effective_query,
                        name=m.name,
                        tool_call_id=m.tool_call_id,
                        tool_calls=m.tool_calls,
                    )
                )
                found_last_user = True
            else:
                messages_to_send.append(m)
        messages_to_send.reverse()

        upstream_response: UpstreamLLMResponse | None = None

        async def call_model() -> str:
            nonlocal upstream_response
            upstream_res = await call_upstream_llm_detailed(
                prompt=effective_query,
                tenant_id=tenant_id,
                model=request.model,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                compiled_prompt=compiled,
                tools=request.tools,
                messages=messages_to_send,
                response_format=request.response_format,
                correlation_id=correlation_id,
            )
            if upstream_res is None:
                raise ProviderUnavailableError(
                    message="All upstream providers failed for gateway inference",
                    provider="ai_gateway",
                    model=request.model,
                    status_code=503,
                )
            upstream_response = upstream_res
            return upstream_res.text

        try:
            output_text = await self.breaker.call_with_fallback(call_model)
        except CircuitBreakerOpenException:
            await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
            raise ProviderUnavailableError(
                message="Gateway circuit breaker is open; upstream providers temporarily unavailable",
                provider="ai_gateway",
                model=request.model,
                status_code=503,
            ) from None
        except Exception:
            await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
            raise

        # Output Inspection & Leakage Blocking
        from app.guardrails import GuardrailsEngine
        from app.telemetry.metrics import metrics

        sanitized_output, leak_detected = GuardrailsEngine.inspect_and_sanitize_output(
            output_text, tenant_id
        )
        if leak_detected:
            await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
            metrics.record_security_incident("OUTPUT_DATA_LEAKAGE", tenant_id)
            raise RuntimeError(
                "Output blocked due to security data leakage policy violation."
            )
        output_text = sanitized_output

        telemetry = upstream_response.telemetry if upstream_response else None
        telemetry_output = int(getattr(telemetry, "output_tokens", 0) or 0)
        completion_tokens = (
            telemetry_output
            if telemetry_output > 0
            else max(1, estimate_tokens(output_text))
        )
        req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        latency_ms = int((time.perf_counter() - start_t) * 1000.0)

        provider_cache_meta = telemetry.model_dump() if telemetry else None

        optimized_input_tokens = TokenAccounting.calculate_envelope_tokens(
            messages=messages_to_send,
            tools=request.tools,
            model=request.model,
        )
        physical_tokens_pruned = max(0, raw_input_tokens - optimized_input_tokens)
        served_model = (
            upstream_response.model
            if (
                upstream_response
                and upstream_response.model
                and upstream_response.model != "unknown"
            )
            else request.model
        )

        record = TokenAccounting.record_transaction(
            request_id=req_id,
            tenant_id=tenant_id,
            model=served_model,
            raw_input_tokens=raw_input_tokens,
            optimized_input_tokens=optimized_input_tokens,
            physical_tokens_pruned=physical_tokens_pruned,
            completion_tokens=completion_tokens,
            cache_hit=False,
            cache_type="none",
            provider_telemetry=telemetry,
        )

        if upstream_response is not None:
            await self.cache_mgr.set(
                prompt=last_user_msg,
                tenant_id=tenant_id,
                response=output_text,
                model=request.model,
                provider=provider,
                system_instructions=system_instructions,
                messages=messages_as_dicts,
                tools=request.tools,
                response_format=request.response_format,
                generation_params=generation_params,
            )

        if record.tokens_saved > 0:
            await self.quota_mgr.record_tokens_saved(tenant_id, record.tokens_saved)

        try:
            await get_finops_service().record_upstream_inference(
                request_id=req_id,
                tenant_id=tenant_id,
                provider=telemetry.provider if telemetry else provider,
                model=served_model,
                requested_model=request.model,
                raw_tokens=record.raw_input_tokens,
                optimized_tokens=record.optimized_input_tokens,
                output_tokens=record.completion_tokens,
                provider_usage=telemetry.model_dump() if telemetry else None,
                provider_cached_tokens=record.provider_cached_input_tokens,
                provider_cache_write_tokens=telemetry.cache_write_tokens
                if telemetry
                else 0,
                reservation=reservation,
                metadata={
                    "source": "gateway",
                    "user_id": user_id,
                    "latency_ms": latency_ms,
                    "prefix_hash": compiled.static_prefix_hash,
                },
            )
        except Exception:
            logger.exception(
                "FinOps settlement failed for request %s (tenant %s)", req_id, tenant_id
            )

        return GatewayChatResponse(
            id=req_id,
            created=now_ts,
            model=served_model,
            choices=[
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": output_text},
                    "finish_reason": "stop",
                }
            ],
            usage={
                "prompt_tokens": record.optimized_input_tokens,
                "completion_tokens": record.completion_tokens,
                "total_tokens": record.optimized_input_tokens
                + record.completion_tokens,
            },
            cached=False,
            tokens_saved=record.tokens_saved,
            reduction_percentage=record.reduction_percentage,
            provider_cache=provider_cache_meta,
        )

    async def chat_completions_stream(
        self,
        tenant_id: str,
        request: GatewayChatRequest,
        raw_request: Any = None,
        correlation_id: str | None = None,
        user_id: str = "system",
    ) -> AsyncGenerator[str, None]:
        """Stream real upstream SSE chunks with pre-first-token failover and usage settlement."""
        start_t = time.perf_counter()
        req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        now_ts = int(time.time())

        last_user_msg = (
            next(
                (
                    m.content
                    for m in reversed(request.messages)
                    if m.role == "user" and m.content
                ),
                "",
            )
            or ""
        )
        raw_input_tokens = TokenAccounting.calculate_envelope_tokens(
            messages=request.messages,
            tools=request.tools,
            model=request.model,
        )

        # 1. Atomic quota reservation
        est_cost_usd = calculate_baseline_cost(
            model=request.model,
            raw_input_tokens=raw_input_tokens,
            output_tokens=request.max_tokens,
        )
        reservation, deny_msg = await self.quota_mgr.reserve_budget(
            tenant_id,
            estimated_tokens=raw_input_tokens + request.max_tokens,
            estimated_cost_usd=est_cost_usd,
        )
        if reservation is None:
            raise ValueError(deny_msg or "Token budget quota exceeded")

        system_instructions = "\n".join(
            m.content or "" for m in request.messages if m.role == "system"
        )
        messages_as_dicts: list[dict[str, Any]] = [
            _message_to_cache_dict(m) for m in request.messages
        ]
        generation_params = {
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        provider = get_provider_registry().resolve_provider_name_for_model(
            request.model
        )

        # 2. Tier 1 Exact Match Cache (opt-in via EXACT_CACHE_ENABLED)
        cache_entry = await self.cache_mgr.get(
            last_user_msg,
            tenant_id=tenant_id,
            model=request.model,
            provider=provider,
            system_instructions=system_instructions,
            messages=messages_as_dicts,
            tools=request.tools,
            response_format=request.response_format,
            generation_params=generation_params,
            exact_only=True,
        )
        if cache_entry is not None:
            from app.guardrails import GuardrailsEngine
            from app.telemetry.metrics import metrics

            sanitized_cached, cache_leaked = (
                GuardrailsEngine.inspect_and_sanitize_output(
                    cache_entry.response, tenant_id
                )
            )
            if cache_leaked:
                await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
                metrics.record_security_incident("OUTPUT_DATA_LEAKAGE", tenant_id)
                err_payload = {
                    "error": {
                        "message": "Output blocked due to security data leakage policy violation.",
                        "type": "security_violation",
                    }
                }
                yield f"data: {json.dumps(err_payload)}\n\n"
                yield "data: [DONE]\n\n"
                return

            chunk = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": now_ts,
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": sanitized_cached},
                        "finish_reason": None,
                    }
                ],
            }
            yield f"data: {json.dumps(chunk)}\n\n"

            final_chunk = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": now_ts,
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": "stop",
                    }
                ],
            }
            yield f"data: {json.dumps(final_chunk)}\n\n"
            yield "data: [DONE]\n\n"

            est_completion = max(1, estimate_tokens(cache_entry.response))
            record = TokenAccounting.record_transaction(
                request_id=req_id,
                tenant_id=tenant_id,
                model=request.model,
                raw_input_tokens=raw_input_tokens,
                optimized_input_tokens=0,
                completion_tokens=est_completion,
                cache_hit=True,
                cache_type=cache_entry.cache_type or "exact",
            )
            await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
            await self.quota_mgr.record_tokens_saved(tenant_id, record.tokens_saved)
            with contextlib.suppress(Exception):
                await get_finops_service().record_cache_hit(
                    request_id=req_id,
                    tenant_id=tenant_id,
                    model=request.model,
                    raw_tokens=record.raw_input_tokens,
                    output_tokens=est_completion,
                    cache_type=cache_entry.cache_type or "exact",
                    metadata={
                        "source": "gateway",
                        "user_id": user_id,
                        "latency_ms": int((time.perf_counter() - start_t) * 1000.0),
                    },
                )
            return

        # 3. True upstream SSE streaming with pre-first-token failover
        compiler = get_two_zone_compiler()
        compiled = compiler.partition_messages(request.messages)
        streamed_parts: list[str] = []
        stream_telemetry: Any | None = None
        served_model = request.model
        served_provider = provider
        emitted_any = False
        completed_cleanly = False
        leak_blocked = False
        disconnected = False

        from app.guardrails import GuardrailsEngine
        from app.telemetry.metrics import metrics

        try:
            async for up_chunk in call_upstream_llm_stream_chunks(
                prompt=last_user_msg,
                tenant_id=tenant_id,
                model=request.model,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                compiled_prompt=compiled,
                tools=request.tools,
                messages=request.messages,
                response_format=request.response_format,
                correlation_id=correlation_id,
            ):
                if raw_request and await raw_request.is_disconnected():
                    disconnected = True
                    break

                if getattr(up_chunk, "model", None):
                    served_model = up_chunk.model
                if getattr(up_chunk, "provider", None):
                    served_provider = up_chunk.provider
                if getattr(up_chunk, "telemetry", None) is not None:
                    stream_telemetry = up_chunk.telemetry

                delta_text = getattr(up_chunk, "delta_text", "") or ""
                finish_reason = getattr(up_chunk, "finish_reason", None)
                tool_chunks = getattr(up_chunk, "tool_call_chunks", None)

                if delta_text:
                    sanitized_delta, leaked = (
                        GuardrailsEngine.inspect_and_sanitize_output(
                            delta_text, tenant_id
                        )
                    )
                    if leaked:
                        leak_blocked = True
                        metrics.record_security_incident(
                            "OUTPUT_DATA_LEAKAGE", tenant_id
                        )
                        err_payload = {
                            "error": {
                                "message": "Output blocked due to security data leakage policy violation.",
                                "type": "security_violation",
                            }
                        }
                        yield f"data: {json.dumps(err_payload)}\n\n"
                        yield "data: [DONE]\n\n"
                        break
                    streamed_parts.append(sanitized_delta)
                    delta_obj: dict[str, Any] = {"content": sanitized_delta}
                else:
                    delta_obj = {}

                if tool_chunks:
                    delta_obj["tool_calls"] = tool_chunks

                if delta_obj or finish_reason:
                    emitted_any = True
                    chunk_payload = {
                        "id": req_id,
                        "object": "chat.completion.chunk",
                        "created": now_ts,
                        "model": served_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta_obj,
                                "finish_reason": finish_reason,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk_payload)}\n\n"

            if not leak_blocked and not disconnected:
                if not emitted_any:
                    raise ProviderUnavailableError(
                        message="All upstream providers returned an empty stream",
                        provider="ai_gateway",
                        model=request.model,
                        status_code=503,
                    )
                completed_cleanly = True
                yield "data: [DONE]\n\n"
        finally:
            if leak_blocked or not emitted_any:
                with contextlib.suppress(Exception):
                    await self.quota_mgr.finalize_reservation(reservation, 0, 0.0)
            else:
                full_output = "".join(streamed_parts)
                latency_ms = int((time.perf_counter() - start_t) * 1000.0)
                if stream_telemetry is not None:
                    prov_usage: dict[str, Any] | None = (
                        stream_telemetry.model_dump()
                        if hasattr(stream_telemetry, "model_dump")
                        else dict(stream_telemetry)
                    )
                    in_tokens = int(
                        (prov_usage or {}).get("uncached_input_tokens", 0)
                    ) + int((prov_usage or {}).get("cached_tokens", 0))
                    out_tokens = int((prov_usage or {}).get("output_tokens", 0))
                    cached_tokens = int((prov_usage or {}).get("cached_tokens", 0))
                    cache_write_tokens = int(
                        (prov_usage or {}).get("cache_write_tokens", 0)
                    )
                    if in_tokens == 0:
                        in_tokens = raw_input_tokens
                    if out_tokens == 0:
                        out_tokens = max(1, estimate_tokens(full_output))
                else:
                    prov_usage = None
                    in_tokens = raw_input_tokens
                    out_tokens = max(1, estimate_tokens(full_output))
                    cached_tokens = 0
                    cache_write_tokens = 0

                record = TokenAccounting.record_transaction(
                    request_id=req_id,
                    tenant_id=tenant_id,
                    model=served_model,
                    raw_input_tokens=raw_input_tokens,
                    optimized_input_tokens=in_tokens,
                    completion_tokens=out_tokens,
                    cache_hit=False,
                    cache_type="none",
                    provider_telemetry=stream_telemetry,
                )
                try:
                    await get_finops_service().record_upstream_inference(
                        request_id=req_id,
                        tenant_id=tenant_id,
                        provider=served_provider,
                        model=served_model,
                        requested_model=request.model,
                        raw_tokens=record.raw_input_tokens,
                        optimized_tokens=in_tokens,
                        output_tokens=out_tokens,
                        provider_usage=prov_usage,
                        provider_cached_tokens=cached_tokens,
                        provider_cache_write_tokens=cache_write_tokens,
                        reservation=reservation,
                        metadata={
                            "route": "gateway_stream",
                            "source": "gateway",
                            "user_id": user_id,
                            "latency_ms": latency_ms,
                        },
                    )
                except Exception:
                    logger.exception(
                        "FinOps settlement failed for stream request %s (tenant %s)",
                        req_id,
                        tenant_id,
                    )
                if completed_cleanly and full_output:
                    await self.cache_mgr.set(
                        prompt=last_user_msg,
                        tenant_id=tenant_id,
                        response=full_output,
                        model=request.model,
                        provider=provider,
                        system_instructions=system_instructions,
                        messages=messages_as_dicts,
                        tools=request.tools,
                        response_format=request.response_format,
                        generation_params=generation_params,
                    )


_quota_manager: QuotaManager | None = None
_gateway_proxy: GatewayInferenceProxy | None = None


def get_quota_manager() -> QuotaManager:
    """Singleton getter for QuotaManager."""
    global _quota_manager
    if _quota_manager is None:
        _quota_manager = QuotaManager()
    return _quota_manager


def get_gateway_proxy() -> GatewayInferenceProxy:
    """Singleton getter for GatewayInferenceProxy."""
    global _gateway_proxy
    if _gateway_proxy is None:
        _gateway_proxy = GatewayInferenceProxy(get_quota_manager())
    return _gateway_proxy
