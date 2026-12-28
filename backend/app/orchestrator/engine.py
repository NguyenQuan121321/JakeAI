"""Single Canonical AI Orchestrator (ReAct / Tool-Calling Loop).

Serves both POST /api/v1/chat/stream and /api/v1/agent/* with:
- Conversation history + system instruction preservation
- Real upstream streaming with pre-first-token failover
- Native tool calling + strict JSON fallback
- Unified ToolPolicyEngine + Pydantic v2 validation
- Deterministic citation & safety verification
- Per-step real input/output token and Decimal cost accounting
- Cooperative cancellation & SQL persistence into agent_runs / agent_run_steps
- Zero token/secret persistence and zero fabricated fallback responses
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.core.config import get_settings
from app.core.llm_provider import (
    call_upstream_llm_detailed,
    call_upstream_llm_stream_chunks,
)
from app.core.structured_output import extract_json_dict
from app.db.repositories.agent_run_repo import AgentRunRepository
from app.db.session import get_db_session
from app.finops.budget import QuotaReservation, get_budget_manager
from app.finops.pricing import calculate_baseline_cost, get_pricing
from app.finops.service import get_finops_service
from app.guardrails import GuardrailsEngine
from app.optimizer.context_optimizer import WorkloadType, get_context_optimizer
from app.optimizer.semantic_cache import get_semantic_cache_manager
from app.optimizer.token_accounting import TokenAccounting
from app.optimizer.token_pruner import estimate_tokens
from app.orchestrator.models import (
    OrchestratorEvent,
    RunRequest,
    RunStatus,
    ToolExecutionContext,
)
from app.orchestrator.tools import get_tool_registry
from app.orchestrator.verifier import OrchestratorVerifier
from app.providers.base import ChatMessage
from app.providers.errors import ErrorCategory, ProviderError, sanitize_error_message
from app.telemetry.metrics import metrics

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.orchestrator.tool_registry import ToolRegistry

logger = logging.getLogger(__name__)

_DEFAULT_SYSTEM_INSTRUCTION = (
    "You are JakeAI, a universal AI orchestration assistant. "
    "Use available tools accurately when needed to ground your answers in real data. "
    "Never fabricate facts, citations, or account figures. "
    "Respond concisely in the same language as the user."
)

_SENSITIVE_KEY_FRAGMENTS = ("authorization", "token", "secret", "password", "api_key")
_MAX_PREVIEW_CHARS = 2048
_MAX_HISTORY_MESSAGES = 20


def _redact_value(value: Any, bearer_token: str | None = None) -> Any:
    """Recursively redact sensitive keys and raw bearer JWT strings."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if any(frag in str(k).lower() for frag in _SENSITIVE_KEY_FRAGMENTS):
                cleaned[str(k)] = "[REDACTED]"
            else:
                cleaned[str(k)] = _redact_value(v, bearer_token)
        return cleaned
    if isinstance(value, list):
        return [_redact_value(item, bearer_token) for item in value]
    if isinstance(value, str) and bearer_token and bearer_token in value:
        return value.replace(bearer_token, "[REDACTED]")
    return value


def _safe_preview(output: Any, bearer_token: str | None = None) -> str:
    """Serialize, redact, and cap tool result preview at 2 KB."""
    redacted = _redact_value(output, bearer_token)
    try:
        text = (
            redacted
            if isinstance(redacted, str)
            else json.dumps(redacted, separators=(",", ":"), default=str)
        )
    except Exception:
        text = str(redacted)
    if bearer_token and bearer_token in text:
        text = text.replace(bearer_token, "[REDACTED]")
    if len(text) <= _MAX_PREVIEW_CHARS:
        return text
    return text[: _MAX_PREVIEW_CHARS - 16] + "...[truncated]"


def _parse_uuid(raw: str | None) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _merge_tool_call_chunks(
    acc: dict[int, dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> None:
    """Accumulate OpenAI/Anthropic/Gemini streaming tool call fragments."""
    for pos, raw in enumerate(chunks):
        idx = int(raw.get("index", pos) or 0)
        entry = acc.setdefault(
            idx,
            {
                "id": "",
                "type": "function",
                "function": {"name": "", "arguments": ""},
            },
        )
        if raw.get("id"):
            entry["id"] = str(raw["id"])
        fn = raw.get("function")
        if isinstance(fn, dict):
            if fn.get("name"):
                entry["function"]["name"] = str(fn["name"])
            if "arguments" in fn and fn["arguments"] is not None:
                arg_piece = fn["arguments"]
                if isinstance(arg_piece, dict):
                    entry["function"]["arguments"] = json.dumps(arg_piece)
                else:
                    entry["function"]["arguments"] += str(arg_piece)


def _normalize_tool_call(
    raw: dict[str, Any], fallback_id: str
) -> tuple[str, str, dict[str, Any]]:
    """Return (call_id, tool_name, arguments_dict) from a tool call object."""
    call_id = str(raw.get("id") or fallback_id)
    if raw.get("type") == "tool_use":
        name = str(raw.get("name") or "")
        raw_input = raw.get("input")
        args: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        return call_id, name, args
    raw_fn = raw.get("function")
    fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
    name = str(fn.get("name") or raw.get("name") or raw.get("tool_name") or "")
    raw_args = fn.get("arguments")
    if raw_args is None:
        raw_args = raw.get("arguments", {})
    args = {}
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if stripped:
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    args = parsed
            except json.JSONDecodeError:
                args = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    return call_id, name, args


def _estimate_cost_decimal(
    model: str, input_tokens: int, output_tokens: int
) -> Decimal:
    """Compute fallback USD cost strictly as Decimal."""
    pricing = get_pricing(model)
    raw = (
        Decimal(max(0, input_tokens)) * Decimal(str(pricing.input_per_million))
        + Decimal(max(0, output_tokens)) * Decimal(str(pricing.output_per_million))
    ) / Decimal("1000000")
    return raw.quantize(Decimal("0.00000001"))


class Orchestrator:
    """Canonical bounded ReAct / tool-calling orchestrator."""

    def __init__(self, tool_registry: ToolRegistry | None = None) -> None:
        self.tool_registry = tool_registry or get_tool_registry()

    async def _persist_step(
        self,
        tenant_id: str,
        run_uuid: uuid.UUID | None,
        *,
        step_index: int,
        kind: str,
        status: str,
        tool_name: str | None = None,
        args_json: dict[str, Any] | None = None,
        result_preview: str | None = None,
        duration_ms: int = 0,
        bearer_token: str | None = None,
    ) -> None:
        if run_uuid is None:
            return
        try:
            clean_args = (
                _redact_value(args_json, bearer_token)
                if args_json is not None
                else None
            )
            clean_preview = (
                _safe_preview(result_preview, bearer_token)
                if result_preview is not None
                else None
            )
            async with get_db_session() as session:
                repo = AgentRunRepository(session)
                await repo.add_step(
                    tenant_id,
                    run_id=run_uuid,
                    step_index=step_index,
                    kind=kind,
                    status=status,
                    tool_name=tool_name,
                    args_json=clean_args,
                    result_preview=clean_preview,
                    duration_ms=duration_ms,
                )
        except Exception as exc:
            logger.debug(
                "Could not persist agent_run_step (run=%s): %s",
                run_uuid,
                type(exc).__name__,
            )

    async def _update_run_record(
        self,
        tenant_id: str,
        run_uuid: uuid.UUID | None,
        *,
        status: str | None = None,
        final_output: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: Decimal | None = None,
        error_message: str | None = None,
        completed_at: datetime | None = None,
    ) -> None:
        if run_uuid is None:
            return
        try:
            async with get_db_session() as session:
                repo = AgentRunRepository(session)
                await repo.update_run(
                    tenant_id,
                    run_uuid,
                    status=status,
                    final_output=final_output,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost_usd,
                    error_message=error_message,
                    completed_at=completed_at,
                )
        except Exception as exc:
            logger.debug(
                "Could not update agent_run (run=%s): %s",
                run_uuid,
                type(exc).__name__,
            )

    async def _is_cancelled(
        self,
        tenant_id: str,
        run_uuid: uuid.UUID | None,
        cancel_check: Callable[[], Awaitable[bool]] | None,
    ) -> bool:
        if cancel_check is not None:
            try:
                if await cancel_check():
                    return True
            except Exception as exc:
                logger.debug("Cancel check failed: %s", type(exc).__name__)
        if run_uuid is not None:
            try:
                async with get_db_session() as session:
                    repo = AgentRunRepository(session)
                    if await repo.is_cancel_requested(tenant_id, run_uuid):
                        return True
            except Exception as exc:
                logger.debug("DB cancel check failed: %s", type(exc).__name__)
        return False

    async def _settle_finops(
        self,
        *,
        request_id: str,
        tenant_id: str,
        user_id: str,
        source: str,
        provider: str,
        model: str,
        raw_input_tokens: int,
        optimized_input_tokens: int,
        input_tokens_actual: int,
        output_tokens_actual: int,
        cost_usd_actual: Decimal,
        latency_ms: int,
        run_id: str | None,
        conversation_id: str | None,
        reservation: QuotaReservation | None,
        provider_cached_tokens: int = 0,
        provider_cache_write_tokens: int = 0,
    ) -> Any:
        record = TokenAccounting.record_transaction(
            request_id=request_id,
            tenant_id=tenant_id,
            model=model,
            raw_input_tokens=raw_input_tokens,
            optimized_input_tokens=(
                input_tokens_actual
                if input_tokens_actual > 0
                else optimized_input_tokens
            ),
            completion_tokens=output_tokens_actual,
            cache_hit=False,
            cache_type="none",
        )
        svc = get_finops_service()
        provider_usage = (
            {
                "prompt_tokens": input_tokens_actual,
                "completion_tokens": output_tokens_actual,
                "total_tokens": input_tokens_actual + output_tokens_actual,
                "cost_usd": float(cost_usd_actual),
            }
            if (input_tokens_actual > 0 or output_tokens_actual > 0)
            else None
        )
        metadata: dict[str, Any] = {
            "source": source,
            "user_id": user_id,
            "latency_ms": latency_ms,
            "route": f"{source}_orchestrator",
        }
        if run_id:
            metadata["run_id"] = run_id
        if conversation_id:
            metadata["conversation_id"] = conversation_id
        await svc.record_upstream_inference(
            request_id=request_id,
            tenant_id=tenant_id,
            provider=provider,
            model=model,
            raw_tokens=raw_input_tokens,
            optimized_tokens=(
                input_tokens_actual
                if input_tokens_actual > 0
                else optimized_input_tokens
            ),
            output_tokens=output_tokens_actual,
            provider_usage=provider_usage,
            provider_cached_tokens=provider_cached_tokens,
            provider_cache_write_tokens=provider_cache_write_tokens,
            reservation=reservation,
            metadata=metadata,
        )
        return record

    async def _refund_reservation(self, reservation: QuotaReservation | None) -> None:
        if reservation is None:
            return
        try:
            await get_budget_manager().finalize_reservation(reservation, 0, 0.0)
        except Exception:
            logger.exception(
                "Reservation refund failed for %s", reservation.reservation_id
            )

    async def run_stream(
        self,
        request: RunRequest,
        exec_ctx: ToolExecutionContext,
        *,
        reservation: QuotaReservation | None = None,
        cancel_check: Callable[[], Awaitable[bool]] | None = None,
        bypass_cache: bool = False,
    ) -> AsyncIterator[OrchestratorEvent]:
        """Execute one bounded ReAct / tool-calling orchestration run as SSE events."""
        start_time = time.perf_counter()
        settings = get_settings()
        tenant_id = exec_ctx.tenant_context.tenant_id
        user_id = exec_ctx.tenant_context.user_id
        bearer_token = exec_ctx.bearer_token
        run_uuid = _parse_uuid(request.run_id or exec_ctx.run_id)
        conversation_id = request.conversation_id or exec_ctx.conversation_id
        request_id = (
            request.request_id
            or f"{request.source}-{request.run_id or uuid.uuid4().hex[:12]}"
        )
        model_name = request.model or "gemini-1.5-flash"
        hard_cap = int(getattr(settings, "ORCHESTRATOR_HARD_MAX_STEPS", 10))
        max_steps = max(1, min(request.max_steps, hard_cap))
        default_timeout = float(
            getattr(settings, "ORCHESTRATOR_RUN_TIMEOUT_SECONDS", 120.0)
        )
        timeout_seconds = (
            float(request.timeout_seconds)
            if request.timeout_seconds is not None
            else default_timeout
        )
        system_instruction = request.system_instruction or _DEFAULT_SYSTEM_INSTRUCTION

        metrics.stream_started()
        owns_reservation = reservation is None
        active_reservation = reservation
        settled = False
        step_counter = 0

        total_input_tokens = 0
        total_output_tokens = 0
        total_cost_usd = Decimal("0")
        total_cached_tokens = 0
        total_cache_write_tokens = 0
        provider_used = "unknown"
        model_used = model_name

        # 0. Perimeter Input Guardrail Check
        guard_decision = GuardrailsEngine.inspect_input(request.prompt)
        if not guard_decision.allowed:
            await self._refund_reservation(active_reservation)
            raw_guard_msg = guard_decision.reason or "Request blocked by guardrail."
            guard_msg = (
                raw_guard_msg
                if "guardrail violation" in raw_guard_msg.lower()
                else f"Guardrail violation: {raw_guard_msg}"
            )
            await self._update_run_record(
                tenant_id,
                run_uuid,
                status=RunStatus.FAILED.value,
                error_message=guard_msg,
                completed_at=datetime.now(UTC),
            )
            metrics.stream_completed(
                round((time.perf_counter() - start_time) * 1000, 2)
            )
            yield OrchestratorEvent(
                event="error",
                data={
                    "code": guard_decision.violation_type or "GUARDRAIL_VIOLATION",
                    "message": guard_msg,
                    "retryable": False,
                    "conversation_id": conversation_id,
                },
            )
            return

        # 1. PII Redaction & Optional Dynamic/RAG Context Optimization
        sanitized_prompt, _ = GuardrailsEngine.redact_pii(request.prompt)
        opt_dynamic = request.dynamic_context
        opt_rag = request.rag_context
        if opt_dynamic or opt_rag:
            ctx_opt = get_context_optimizer()
            if opt_dynamic:
                res_dyn = ctx_opt.optimize_dynamic_context(
                    dynamic_context=str(opt_dynamic),
                    user_query=sanitized_prompt,
                )
                opt_dynamic = (
                    res_dyn.content if not res_dyn.fallback_used else opt_dynamic
                )
            if opt_rag:
                res_rag = ctx_opt.optimize_dynamic_context(
                    dynamic_context=str(opt_rag),
                    user_query=sanitized_prompt,
                    workload_type=WorkloadType.RAG,
                )
                opt_rag = res_rag.content if not res_rag.fallback_used else opt_rag

        raw_prompt_tokens = TokenAccounting.calculate_envelope_tokens(
            messages=request.messages,
            system_instruction=system_instruction,
            user_query=sanitized_prompt,
            dynamic_context=request.dynamic_context,
            rag_context=request.rag_context,
            model=model_name,
        )
        optimized_prompt_tokens = TokenAccounting.calculate_envelope_tokens(
            messages=request.messages,
            system_instruction=system_instruction,
            user_query=sanitized_prompt,
            dynamic_context=opt_dynamic,
            rag_context=opt_rag,
            model=model_name,
        )

        # 2. Pre-flight FinOps Budget Reservation (when caller did not reserve)
        if active_reservation is None:
            est_cost = calculate_baseline_cost(
                model=model_name,
                raw_input_tokens=optimized_prompt_tokens,
                output_tokens=request.max_tokens,
            )
            active_reservation, deny_msg = await get_budget_manager().reserve_budget(
                tenant_id,
                estimated_tokens=optimized_prompt_tokens + request.max_tokens,
                estimated_cost_usd=est_cost,
            )
            if active_reservation is None:
                await self._update_run_record(
                    tenant_id,
                    run_uuid,
                    status=RunStatus.FAILED.value,
                    error_message=deny_msg or "Quota exceeded",
                    completed_at=datetime.now(UTC),
                )
                metrics.stream_completed(
                    round((time.perf_counter() - start_time) * 1000, 2)
                )
                yield OrchestratorEvent(
                    event="error",
                    data={
                        "code": "QUOTA_EXCEEDED",
                        "message": deny_msg or "Token budget quota exceeded.",
                        "retryable": False,
                        "conversation_id": conversation_id,
                    },
                )
                return

        # 3. Opt-in Tier-1 Exact Cache (chat path only)
        cache_mgr = get_semantic_cache_manager()
        cache_params = request.cache_parameters or {}
        cache_gen_params: dict[str, Any] = {
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        raw_extra_gen = cache_params.get("generation_params")
        if isinstance(raw_extra_gen, dict):
            cache_gen_params.update(raw_extra_gen)
        cache_identity_kwargs: dict[str, Any] = {
            "prompt": sanitized_prompt,
            "tenant_id": tenant_id,
            "model": model_name,
            "system_instructions": system_instruction,
            "messages": [m.model_dump() for m in request.messages],
            "rag_context": opt_rag,
            "dynamic_context": opt_dynamic,
            "tools": cache_params.get("tools"),
            "response_format": request.response_format,
            "generation_params": cache_gen_params,
        }
        if (
            request.source == "chat"
            and settings.EXACT_CACHE_ENABLED
            and not bypass_cache
        ):
            cached = await cache_mgr.get(**cache_identity_kwargs, exact_only=True)
            if cached is not None:
                await self._refund_reservation(active_reservation)
                settled = True
                cache_kind = cached.cache_type or "exact"
                est_comp = max(1, estimate_tokens(cached.response))
                record = TokenAccounting.record_transaction(
                    request_id=request_id,
                    tenant_id=tenant_id,
                    model=model_name,
                    raw_input_tokens=raw_prompt_tokens,
                    optimized_input_tokens=0,
                    completion_tokens=est_comp,
                    cache_hit=True,
                    cache_type=cache_kind,
                )
                await get_finops_service().record_cache_hit(
                    request_id=request_id,
                    tenant_id=tenant_id,
                    model=model_name,
                    raw_tokens=raw_prompt_tokens,
                    output_tokens=est_comp,
                    cache_type=cache_kind,
                    metadata={"source": request.source, "user_id": user_id},
                )
                yield OrchestratorEvent(
                    event="status",
                    data={
                        "stage": "streaming",
                        "phase": "cache_hit",
                        "source": "semantic_cache",
                        "message": f"Retrieved from {cache_kind} cache.",
                        "step": 1,
                        "cache_hit": True,
                    },
                )
                yield OrchestratorEvent(
                    event="token",
                    data={
                        "content": cached.response,
                        "delta": cached.response,
                        "token": cached.response,
                    },
                )
                latency_ms = int((time.perf_counter() - start_time) * 1000)
                yield OrchestratorEvent(
                    event="telemetry",
                    data={
                        "model": model_name,
                        "provider": "jakeai_cache",
                        "input_tokens": 0,
                        "output_tokens": est_comp,
                        "cost_usd": 0.0,
                        "latency_ms": latency_ms,
                        "tokens_saved": record.tokens_saved,
                        "billed_tokens": record.actual_billed_tokens,
                        "cache_hit": cache_kind,
                    },
                )
                metrics.stream_completed(float(latency_ms))
                yield OrchestratorEvent(
                    event="done",
                    data={
                        "run_id": request.run_id or "",
                        "conversation_id": conversation_id or "",
                        "finish_reason": "stop",
                        "cache_hit": cache_kind,
                    },
                )
                return

        # 4. Planning & Conversation Assembly
        await self._update_run_record(
            tenant_id, run_uuid, status=RunStatus.RUNNING.value
        )
        yield OrchestratorEvent(
            event="status",
            data={
                "stage": "planning",
                "message": "Assembling context and permitted tools.",
                "step": 1,
            },
        )

        exclude_tools: frozenset[str] = (
            frozenset() if request.enable_rag else frozenset({"rag_search"})
        )
        tool_schemas: list[dict[str, Any]] | None = (
            self.tool_registry.to_openai_tools(
                exec_ctx.tenant_context, exclude=exclude_tools
            )
            if request.enable_tools
            else None
        )
        if tool_schemas == []:
            tool_schemas = None

        # Preserve system instructions, bounded history, optional context, and user prompt.
        loop_messages: list[ChatMessage] = [
            ChatMessage(role="system", content=system_instruction)
        ]
        for hist in request.messages[-_MAX_HISTORY_MESSAGES:]:
            if hist.role in ("system", "developer"):
                continue
            loop_messages.append(hist)

        user_content_parts: list[str] = []
        if opt_rag:
            user_content_parts.append(f"Retrieved Context:\n{opt_rag}")
        if opt_dynamic:
            user_content_parts.append(f"Additional Context:\n{opt_dynamic}")
        user_content_parts.append(sanitized_prompt)
        loop_messages.append(
            ChatMessage(role="user", content="\n\n".join(user_content_parts))
        )

        retrieved_chunks: list[dict[str, Any]] = []
        tool_outputs_text: list[str] = []
        had_tool_calls = False
        streamed_final_text = False
        final_answer = ""
        finish_reason = "max_steps"

        try:
            # 5. Bounded ReAct / Tool-Calling Loop
            for step in range(1, max_steps + 1):
                if await self._is_cancelled(tenant_id, run_uuid, cancel_check):
                    finish_reason = "cancelled"
                    metrics.record_stream_cancellation(
                        f"/api/v1/{request.source}", reason="client_disconnect"
                    )
                    if total_input_tokens > 0 or total_output_tokens > 0:
                        await self._settle_finops(
                            request_id=request_id,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            source=request.source,
                            provider=provider_used,
                            model=model_used,
                            raw_input_tokens=raw_prompt_tokens,
                            optimized_input_tokens=optimized_prompt_tokens,
                            input_tokens_actual=total_input_tokens,
                            output_tokens_actual=total_output_tokens,
                            cost_usd_actual=total_cost_usd,
                            latency_ms=int((time.perf_counter() - start_time) * 1000),
                            run_id=request.run_id,
                            conversation_id=conversation_id,
                            reservation=active_reservation,
                            provider_cached_tokens=total_cached_tokens,
                            provider_cache_write_tokens=total_cache_write_tokens,
                        )
                    else:
                        await self._refund_reservation(active_reservation)
                    settled = True
                    await self._update_run_record(
                        tenant_id,
                        run_uuid,
                        status=RunStatus.CANCELLED.value,
                        input_tokens=total_input_tokens,
                        output_tokens=total_output_tokens,
                        cost_usd=total_cost_usd,
                        completed_at=datetime.now(UTC),
                    )
                    metrics.stream_completed(
                        round((time.perf_counter() - start_time) * 1000, 2)
                    )
                    yield OrchestratorEvent(
                        event="done",
                        data={
                            "run_id": request.run_id or "",
                            "conversation_id": conversation_id or "",
                            "finish_reason": "cancelled",
                        },
                    )
                    return

                elapsed_s = time.perf_counter() - start_time
                if elapsed_s > timeout_seconds:
                    if total_input_tokens > 0 or total_output_tokens > 0:
                        await self._settle_finops(
                            request_id=request_id,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            source=request.source,
                            provider=provider_used,
                            model=model_used,
                            raw_input_tokens=raw_prompt_tokens,
                            optimized_input_tokens=optimized_prompt_tokens,
                            input_tokens_actual=total_input_tokens,
                            output_tokens_actual=total_output_tokens,
                            cost_usd_actual=total_cost_usd,
                            latency_ms=int(elapsed_s * 1000),
                            run_id=request.run_id,
                            conversation_id=conversation_id,
                            reservation=active_reservation,
                            provider_cached_tokens=total_cached_tokens,
                            provider_cache_write_tokens=total_cache_write_tokens,
                        )
                    else:
                        await self._refund_reservation(active_reservation)
                    settled = True
                    err_msg = (
                        f"Orchestrator run exceeded timeout of {timeout_seconds}s."
                    )
                    await self._update_run_record(
                        tenant_id,
                        run_uuid,
                        status=RunStatus.FAILED.value,
                        input_tokens=total_input_tokens,
                        output_tokens=total_output_tokens,
                        cost_usd=total_cost_usd,
                        error_message=err_msg,
                        completed_at=datetime.now(UTC),
                    )
                    metrics.stream_completed(round(elapsed_s * 1000, 2))
                    yield OrchestratorEvent(
                        event="error",
                        data={
                            "code": "TIMEOUT",
                            "message": err_msg,
                            "retryable": True,
                            "conversation_id": conversation_id,
                        },
                    )
                    return

                yield OrchestratorEvent(
                    event="status",
                    data={
                        "stage": "thinking",
                        "message": f"Step {step}: invoking model {model_name}.",
                        "step": step,
                    },
                )

                llm_start = time.perf_counter()
                step_text = ""
                step_tool_calls: list[dict[str, Any]] = []
                step_telemetry: Any | None = None
                step_streamed_tokens = False
                llm_error: Exception | None = None

                # Prefer true streaming; fall back to detailed complete() only when
                # an adapter fixture does not implement .stream().
                use_stream = request.stream_tokens
                if use_stream:
                    acc_tool_chunks: dict[int, dict[str, Any]] = {}
                    text_parts: list[str] = []
                    suppress_live_tokens = False
                    buffered_first_delta: list[str] = []
                    try:
                        async for chunk in call_upstream_llm_stream_chunks(
                            prompt=sanitized_prompt,
                            tenant_id=tenant_id,
                            model=model_name,
                            system_instruction=system_instruction,
                            temperature=request.temperature,
                            max_tokens=request.max_tokens,
                            tools=tool_schemas,
                            messages=loop_messages,
                            correlation_id=exec_ctx.correlation_id,
                        ):
                            delta = getattr(chunk, "delta_text", "") or ""
                            if getattr(chunk, "provider", None):
                                provider_used = str(chunk.provider)
                            if getattr(chunk, "model", None):
                                model_used = str(chunk.model)
                            if getattr(chunk, "telemetry", None) is not None:
                                step_telemetry = chunk.telemetry
                            raw_tc = getattr(chunk, "tool_call_chunks", None)
                            if raw_tc:
                                suppress_live_tokens = True
                                _merge_tool_call_chunks(acc_tool_chunks, list(raw_tc))
                            if delta:
                                text_parts.append(delta)
                                # Buffer briefly while checking for structured JSON tool-call fallback.
                                if (
                                    not text_parts[0].lstrip().startswith(("{", "```"))
                                    and not suppress_live_tokens
                                ):
                                    if buffered_first_delta:
                                        for b in buffered_first_delta:
                                            yield OrchestratorEvent(
                                                event="token",
                                                data={
                                                    "content": b,
                                                    "delta": b,
                                                    "token": b,
                                                },
                                            )
                                        buffered_first_delta.clear()
                                    yield OrchestratorEvent(
                                        event="token",
                                        data={
                                            "content": delta,
                                            "delta": delta,
                                            "token": delta,
                                        },
                                    )
                                    step_streamed_tokens = True
                                elif not suppress_live_tokens:
                                    buffered_first_delta.append(delta)
                        step_text = "".join(text_parts)
                        if acc_tool_chunks:
                            step_tool_calls = [
                                acc_tool_chunks[k] for k in sorted(acc_tool_chunks)
                            ]
                    except (AttributeError, NotImplementedError):
                        use_stream = False
                    except Exception as exc:
                        llm_error = exc

                if not use_stream and llm_error is None:
                    try:
                        detailed = await call_upstream_llm_detailed(
                            prompt=sanitized_prompt,
                            tenant_id=tenant_id,
                            model=model_name,
                            system_instruction=system_instruction,
                            temperature=request.temperature,
                            max_tokens=request.max_tokens,
                            tools=tool_schemas,
                            messages=loop_messages,
                            correlation_id=exec_ctx.correlation_id,
                        )
                    except Exception as exc:
                        detailed = None
                        llm_error = exc

                    if detailed is None:
                        if llm_error is None:
                            llm_error = RuntimeError(
                                "Upstream LLM provider returned no response."
                            )
                    else:
                        step_text = detailed.text or ""
                        provider_used = detailed.provider or provider_used
                        model_used = detailed.model or model_used
                        step_telemetry = detailed.telemetry
                        if detailed.tool_calls:
                            step_tool_calls = list(detailed.tool_calls)

                llm_duration_ms = int((time.perf_counter() - llm_start) * 1000)

                if llm_error is not None:
                    err_code = "PROVIDER_ERROR"
                    retryable = True
                    if isinstance(llm_error, ProviderError):
                        err_code = llm_error.category.value.upper()
                        retryable = llm_error.category in (
                            ErrorCategory.RETRYABLE,
                            ErrorCategory.PROVIDER_UNAVAILABLE,
                            ErrorCategory.QUOTA,
                        )
                    err_detail = (
                        sanitize_error_message(str(llm_error))
                        or "Upstream LLM provider unavailable."
                    )
                    await self._persist_step(
                        tenant_id,
                        run_uuid,
                        step_index=step_counter,
                        kind="error",
                        status="failed",
                        args_json={"model": model_name, "step": step},
                        result_preview=err_detail,
                        duration_ms=llm_duration_ms,
                        bearer_token=bearer_token,
                    )
                    step_counter += 1
                    if total_input_tokens > 0 or total_output_tokens > 0:
                        await self._settle_finops(
                            request_id=request_id,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            source=request.source,
                            provider=provider_used,
                            model=model_used,
                            raw_input_tokens=raw_prompt_tokens,
                            optimized_input_tokens=optimized_prompt_tokens,
                            input_tokens_actual=total_input_tokens,
                            output_tokens_actual=total_output_tokens,
                            cost_usd_actual=total_cost_usd,
                            latency_ms=int((time.perf_counter() - start_time) * 1000),
                            run_id=request.run_id,
                            conversation_id=conversation_id,
                            reservation=active_reservation,
                            provider_cached_tokens=total_cached_tokens,
                            provider_cache_write_tokens=total_cache_write_tokens,
                        )
                    else:
                        await self._refund_reservation(active_reservation)
                    settled = True
                    await self._update_run_record(
                        tenant_id,
                        run_uuid,
                        status=RunStatus.FAILED.value,
                        input_tokens=total_input_tokens,
                        output_tokens=total_output_tokens,
                        cost_usd=total_cost_usd,
                        error_message=err_detail,
                        completed_at=datetime.now(UTC),
                    )
                    metrics.stream_completed(
                        round((time.perf_counter() - start_time) * 1000, 2)
                    )
                    yield OrchestratorEvent(
                        event="error",
                        data={
                            "code": err_code,
                            "message": err_detail,
                            "retryable": retryable,
                            "conversation_id": conversation_id,
                        },
                    )
                    return

                # Accumulate real token/cost accounting for this LLM step.
                step_in = 0
                step_out = 0
                step_cached = 0
                step_cache_write = 0
                step_cost = Decimal("0")
                if step_telemetry is not None:
                    step_cached = int(getattr(step_telemetry, "cached_tokens", 0) or 0)
                    step_uncached = int(
                        getattr(step_telemetry, "uncached_input_tokens", 0) or 0
                    )
                    step_cache_write = int(
                        getattr(step_telemetry, "cache_write_tokens", 0) or 0
                    )
                    step_in = step_uncached + step_cached
                    step_out = int(getattr(step_telemetry, "output_tokens", 0) or 0)
                    raw_cost = getattr(step_telemetry, "actual_cost_usd", 0.0) or 0.0
                    step_cost = Decimal(str(raw_cost)).quantize(Decimal("0.00000001"))

                if step_in == 0 and step_out == 0 and (step_text or step_tool_calls):
                    step_in = (
                        optimized_prompt_tokens
                        if step == 1
                        else max(1, estimate_tokens(step_text))
                    )
                    step_out = max(
                        1, estimate_tokens(step_text or json.dumps(step_tool_calls))
                    )
                    step_cost = _estimate_cost_decimal(model_used, step_in, step_out)
                elif step_cost == Decimal("0") and (step_in > 0 or step_out > 0):
                    step_cost = _estimate_cost_decimal(model_used, step_in, step_out)

                total_input_tokens += step_in
                total_output_tokens += step_out
                total_cached_tokens += step_cached
                total_cache_write_tokens += step_cache_write
                total_cost_usd += step_cost

                await self._persist_step(
                    tenant_id,
                    run_uuid,
                    step_index=step_counter,
                    kind="llm",
                    status="completed",
                    args_json={
                        "model": model_used,
                        "provider": provider_used,
                        "step": step,
                    },
                    result_preview=(
                        f"tokens={step_in}+{step_out}; "
                        + (
                            f"tool_calls={len(step_tool_calls)}"
                            if step_tool_calls
                            else step_text[:200]
                        )
                    ),
                    duration_ms=llm_duration_ms,
                    bearer_token=bearer_token,
                )
                step_counter += 1

                # Strict JSON fallback when native tool_calls were not emitted.
                parsed_json = (
                    extract_json_dict(step_text) if not step_tool_calls else None
                )
                if parsed_json and isinstance(parsed_json, dict):
                    action = str(parsed_json.get("action") or "").lower()
                    if action == "finish" and "output" in parsed_json:
                        final_answer = str(parsed_json.get("output") or "")
                        finish_reason = "stop"
                        streamed_final_text = False
                        break
                    if action == "tool_call" and (
                        parsed_json.get("tool_name") or parsed_json.get("tool")
                    ):
                        tc_name = str(
                            parsed_json.get("tool_name") or parsed_json.get("tool")
                        )
                        tc_args = parsed_json.get("arguments") or {}
                        step_tool_calls = [
                            {
                                "id": f"json_call_{step}",
                                "type": "function",
                                "function": {
                                    "name": tc_name,
                                    "arguments": json.dumps(tc_args),
                                },
                            }
                        ]

                # No tool calls -> final answer for this run.
                if not step_tool_calls:
                    final_answer = step_text
                    finish_reason = "stop"
                    streamed_final_text = step_streamed_tokens
                    break

                # Execute tool calls through canonical ToolRegistry.
                had_tool_calls = True
                loop_messages.append(
                    ChatMessage(
                        role="assistant",
                        content=step_text or None,
                        tool_calls=step_tool_calls,
                    )
                )
                for tc_idx, raw_tc in enumerate(step_tool_calls):
                    call_id, tool_name, tool_args = _normalize_tool_call(
                        raw_tc, f"call_{step}_{tc_idx}"
                    )
                    redacted_args = _redact_value(tool_args, bearer_token)
                    yield OrchestratorEvent(
                        event="status",
                        data={
                            "stage": "tool_call",
                            "message": f"Executing tool '{tool_name}'.",
                            "step": step,
                        },
                    )
                    yield OrchestratorEvent(
                        event="tool_call",
                        data={
                            "step": step,
                            "tool": tool_name,
                            "args": redacted_args,
                            "status": "started",
                        },
                    )

                    result = await self.tool_registry.execute(
                        tool_name=tool_name,
                        arguments=tool_args,
                        exec_ctx=exec_ctx,
                    )
                    preview = _safe_preview(
                        result.output
                        if result.success
                        else (result.error or result.output),
                        bearer_token,
                    )
                    tc_status = "completed" if result.success else "failed"
                    await self._persist_step(
                        tenant_id,
                        run_uuid,
                        step_index=step_counter,
                        kind="tool_call",
                        status=tc_status,
                        tool_name=tool_name,
                        args_json=redacted_args
                        if isinstance(redacted_args, dict)
                        else {},
                        result_preview=preview,
                        duration_ms=result.duration_ms,
                        bearer_token=bearer_token,
                    )
                    step_counter += 1

                    yield OrchestratorEvent(
                        event="tool_call",
                        data={
                            "step": step,
                            "tool": tool_name,
                            "args": redacted_args,
                            "status": tc_status,
                            "duration_ms": result.duration_ms,
                            "result_preview": preview,
                        },
                    )

                    if result.retrieved_chunks:
                        retrieved_chunks.extend(result.retrieved_chunks)
                    tool_outputs_text.append(preview)
                    observation_payload = (
                        result.output
                        if result.success
                        else {
                            "error": result.error or "Tool failed",
                            "details": result.output,
                        }
                    )
                    loop_messages.append(
                        ChatMessage(
                            role="tool",
                            name=tool_name,
                            tool_call_id=call_id,
                            content=_safe_preview(observation_payload, bearer_token),
                        )
                    )
            else:
                # Exhausted max_steps without a final text response.
                finish_reason = "max_steps"
                if not final_answer:
                    final_answer = (
                        f"Reached maximum orchestration step limit ({max_steps}) "
                        "before completing a final answer."
                    )

            # 6. Post-Execution Verification & Deterministic Citations
            yield OrchestratorEvent(
                event="status",
                data={
                    "stage": "verifying",
                    "message": "Verifying citations and output safety.",
                    "step": max(1, step_counter),
                },
            )
            verification = OrchestratorVerifier.verify(
                final_answer=final_answer,
                tenant_id=tenant_id,
                retrieved_chunks=retrieved_chunks,
                tool_outputs=tool_outputs_text,
                bearer_token=bearer_token,
            )
            if verification.leak_detected:
                metrics.record_security_incident("OUTPUT_DATA_LEAKAGE", tenant_id)
                await self._refund_reservation(active_reservation)
                settled = True
                await self._persist_step(
                    tenant_id,
                    run_uuid,
                    step_index=step_counter,
                    kind="verification",
                    status="failed",
                    result_preview="Output blocked by safety guardrail.",
                    bearer_token=bearer_token,
                )
                await self._update_run_record(
                    tenant_id,
                    run_uuid,
                    status=RunStatus.FAILED.value,
                    input_tokens=total_input_tokens,
                    output_tokens=total_output_tokens,
                    cost_usd=total_cost_usd,
                    error_message="Output blocked due to sensitive data leakage policy.",
                    completed_at=datetime.now(UTC),
                )
                metrics.stream_completed(
                    round((time.perf_counter() - start_time) * 1000, 2)
                )
                yield OrchestratorEvent(
                    event="error",
                    data={
                        "code": "OUTPUT_GUARDRAIL_BLOCKED",
                        "message": "Response blocked due to sensitive data leakage policy violation.",
                        "retryable": False,
                        "conversation_id": conversation_id,
                    },
                )
                return

            await self._persist_step(
                tenant_id,
                run_uuid,
                step_index=step_counter,
                kind="verification",
                status="completed",
                result_preview=f"citations={len(verification.citations)}; issues={len(verification.issues)}",
                bearer_token=bearer_token,
            )
            step_counter += 1

            for citation in verification.citations:
                yield OrchestratorEvent(
                    event="citation",
                    data={
                        "index": citation.index,
                        "document_id": citation.document_id,
                        "source": citation.source,
                        "snippet": citation.snippet,
                        "score": citation.score,
                    },
                )

            safe_answer = verification.sanitized_answer
            if safe_answer and not streamed_final_text:
                yield OrchestratorEvent(
                    event="token",
                    data={
                        "content": safe_answer,
                        "delta": safe_answer,
                        "token": safe_answer,
                    },
                )

            if (
                request.source == "chat"
                and settings.EXACT_CACHE_ENABLED
                and not had_tool_calls
                and safe_answer
            ):
                await cache_mgr.set(
                    **cache_identity_kwargs,
                    response=safe_answer,
                    citations=[c.model_dump() for c in verification.citations],
                )

            # 7. FinOps Settlement, Run Persistence, Telemetry & Done
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            accounting_record = await self._settle_finops(
                request_id=request_id,
                tenant_id=tenant_id,
                user_id=user_id,
                source=request.source,
                provider=provider_used,
                model=model_used,
                raw_input_tokens=raw_prompt_tokens,
                optimized_input_tokens=optimized_prompt_tokens,
                input_tokens_actual=total_input_tokens,
                output_tokens_actual=total_output_tokens,
                cost_usd_actual=total_cost_usd,
                latency_ms=latency_ms,
                run_id=request.run_id,
                conversation_id=conversation_id,
                reservation=active_reservation,
                provider_cached_tokens=total_cached_tokens,
                provider_cache_write_tokens=total_cache_write_tokens,
            )
            settled = True

            await self._update_run_record(
                tenant_id,
                run_uuid,
                status=RunStatus.COMPLETED.value,
                final_output=safe_answer,
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                cost_usd=total_cost_usd,
                completed_at=datetime.now(UTC),
            )

            yield OrchestratorEvent(
                event="telemetry",
                data={
                    "model": model_used,
                    "provider": provider_used,
                    "input_tokens": total_input_tokens,
                    "output_tokens": total_output_tokens,
                    "cost_usd": float(total_cost_usd),
                    "latency_ms": latency_ms,
                    "baseline_tokens": raw_prompt_tokens + total_output_tokens,
                    "billed_tokens": accounting_record.actual_billed_tokens,
                    "tokens_saved": accounting_record.tokens_saved,
                },
            )
            metrics.stream_completed(float(latency_ms))
            yield OrchestratorEvent(
                event="done",
                data={
                    "run_id": request.run_id or "",
                    "conversation_id": conversation_id or "",
                    "finish_reason": finish_reason,
                    "citations": [c.model_dump() for c in verification.citations],
                },
            )
        except asyncio.CancelledError:
            metrics.record_stream_cancellation(
                f"/api/v1/{request.source}", reason="client_disconnect"
            )
            if not settled:
                if total_input_tokens > 0 or total_output_tokens > 0:
                    await self._settle_finops(
                        request_id=request_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        source=request.source,
                        provider=provider_used,
                        model=model_used,
                        raw_input_tokens=raw_prompt_tokens,
                        optimized_input_tokens=optimized_prompt_tokens,
                        input_tokens_actual=total_input_tokens,
                        output_tokens_actual=total_output_tokens,
                        cost_usd_actual=total_cost_usd,
                        latency_ms=int((time.perf_counter() - start_time) * 1000),
                        run_id=request.run_id,
                        conversation_id=conversation_id,
                        reservation=active_reservation,
                    )
                elif owns_reservation or active_reservation is not None:
                    await self._refund_reservation(active_reservation)
                await self._update_run_record(
                    tenant_id,
                    run_uuid,
                    status=RunStatus.CANCELLED.value,
                    input_tokens=total_input_tokens,
                    output_tokens=total_output_tokens,
                    cost_usd=total_cost_usd,
                    completed_at=datetime.now(UTC),
                )
            return
        except Exception as exc:
            err_msg = sanitize_error_message(str(exc)) or type(exc).__name__
            if not settled:
                if total_input_tokens > 0 or total_output_tokens > 0:
                    await self._settle_finops(
                        request_id=request_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        source=request.source,
                        provider=provider_used,
                        model=model_used,
                        raw_input_tokens=raw_prompt_tokens,
                        optimized_input_tokens=optimized_prompt_tokens,
                        input_tokens_actual=total_input_tokens,
                        output_tokens_actual=total_output_tokens,
                        cost_usd_actual=total_cost_usd,
                        latency_ms=int((time.perf_counter() - start_time) * 1000),
                        run_id=request.run_id,
                        conversation_id=conversation_id,
                        reservation=active_reservation,
                    )
                else:
                    await self._refund_reservation(active_reservation)
                settled = True
            await self._update_run_record(
                tenant_id,
                run_uuid,
                status=RunStatus.FAILED.value,
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                cost_usd=total_cost_usd,
                error_message=err_msg,
                completed_at=datetime.now(UTC),
            )
            metrics.stream_completed(
                round((time.perf_counter() - start_time) * 1000, 2)
            )
            yield OrchestratorEvent(
                event="error",
                data={
                    "code": "ORCHESTRATOR_ERROR",
                    "message": err_msg,
                    "retryable": False,
                    "conversation_id": conversation_id,
                },
            )


_orchestrator: Orchestrator | None = None


def get_orchestrator() -> Orchestrator:
    """Return the singleton canonical Orchestrator."""
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = Orchestrator()
    return _orchestrator
