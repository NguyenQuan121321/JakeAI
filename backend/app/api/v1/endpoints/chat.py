"""Chat SSE streaming endpoint powered by the Canonical AI Orchestrator."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from app.core.rate_limiter import enforce_rate_limit
from app.core.security import get_current_tenant, verify_internal_perimeter_secret
from app.core.sse import format_sse_event, streaming_sse_headers
from app.db.repositories.conversation_repo import ConversationRepository
from app.db.session import get_db_session
from app.finops.budget import QuotaReservation, get_budget_manager
from app.finops.pricing import calculate_baseline_cost
from app.optimizer.token_accounting import TokenAccounting
from app.orchestrator.engine import get_orchestrator
from app.orchestrator.models import RunRequest, ToolExecutionContext
from app.providers.base import ChatMessage

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from app.core.context import TenantContext

logger = logging.getLogger(__name__)

router = APIRouter()


class ChatStreamRequest(BaseModel):
    """Payload model for chat streaming requests supporting prompt and query aliases."""

    prompt: str = Field(
        default="",
        max_length=8000,
        description="User question or instruction",
    )
    query: str | None = Field(
        default=None,
        max_length=8000,
        description="Alias for prompt",
    )
    conversation_id: str | None = Field(
        default=None,
        max_length=128,
        description="Optional conversation thread ID",
    )
    messages: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Optional prior conversation turns",
    )
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional model execution parameters",
    )

    @model_validator(mode="before")
    @classmethod
    def harmonize_prompt_and_query(cls, data: Any) -> Any:
        if isinstance(data, dict):
            p = data.get("prompt")
            q = data.get("query")
            if not p and q:
                data["prompt"] = q
            elif p and not q:
                data["query"] = p
        return data

    @model_validator(mode="after")
    def validate_content_not_empty(self) -> ChatStreamRequest:
        if not self.prompt.strip():
            raise ValueError("Prompt or query must not be empty.")
        return self


def _extract_bearer_token(request: Request | None) -> str | None:
    if request is None:
        return None
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        return token or None
    return None


def _resolve_conversation_uuid(
    tenant_id: str,
    user_id: str,
    raw_id: str | None,
) -> tuple[uuid.UUID, str]:
    """Map an optional conversation ID string to a deterministic SQL UUID."""
    if not raw_id:
        generated = uuid.uuid4()
        return generated, str(generated)
    try:
        parsed = uuid.UUID(raw_id)
        return parsed, raw_id
    except ValueError:
        mapped = uuid.uuid5(
            uuid.NAMESPACE_URL, f"jakeai:conv:{tenant_id}:{user_id}:{raw_id}"
        )
        return mapped, raw_id


def _parse_history_messages(raw_messages: Any) -> list[ChatMessage]:
    parsed: list[ChatMessage] = []
    if not isinstance(raw_messages, list):
        return parsed
    for item in raw_messages:
        if isinstance(item, ChatMessage):
            parsed.append(item)
        elif isinstance(item, dict) and item.get("role"):
            role = str(item["role"])
            if role in ("user", "assistant", "system", "developer", "tool"):
                parsed.append(
                    ChatMessage(
                        role=role,
                        content=str(item.get("content") or ""),
                        name=(str(item["name"]) if item.get("name") else None),
                        tool_call_id=(
                            str(item["tool_call_id"])
                            if item.get("tool_call_id")
                            else None
                        ),
                    )
                )
    return parsed


async def _prepare_conversation(
    tenant_id: str,
    user_id: str,
    conv_uuid: uuid.UUID,
    prompt: str,
    model: str,
) -> list[ChatMessage]:
    """Ensure SQL conversation row exists, enforce ownership, and load prior turns."""
    async with get_db_session() as session:
        repo = ConversationRepository(session)
        existing = await repo.get_conversation(tenant_id, conv_uuid)
        if existing is not None:
            if existing.user_id != user_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Not found",
                )
            prior_rows = await repo.list_messages(
                tenant_id, conversation_id=conv_uuid, limit=50
            )
            return [
                ChatMessage(role=row.role, content=row.content)
                for row in prior_rows
                if row.role in ("user", "assistant", "system")
            ]
        title = (prompt.strip().splitlines()[0] or "New Conversation")[:200]
        await repo.create_conversation(
            tenant_id,
            user_id=user_id,
            title=title,
            model=model,
            conversation_id=conv_uuid,
        )
        return []


async def _persist_message(
    tenant_id: str,
    conv_uuid: uuid.UUID,
    *,
    role: str,
    content: str,
    citations_json: list[dict[str, Any]] | None = None,
    telemetry_json: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> None:
    try:
        async with get_db_session() as session:
            repo = ConversationRepository(session)
            await repo.add_message(
                tenant_id,
                conversation_id=conv_uuid,
                role=role,
                content=content,
                citations_json=citations_json,
                telemetry_json=telemetry_json,
                request_id=request_id,
            )
    except Exception as exc:
        logger.debug(
            "Failed to persist chat message (conv=%s): %s",
            conv_uuid,
            type(exc).__name__,
        )


def _format_sse_event(event: str, data: dict[str, Any]) -> str:
    return format_sse_event(event, data)


async def generate_chat_stream(
    prompt: str,
    context: TenantContext,
    conversation_id: str,
    request: Request | None = None,
    parameters: dict[str, Any] | None = None,
    reservation: QuotaReservation | None = None,
    history_messages: list[ChatMessage] | None = None,
    conv_uuid: uuid.UUID | None = None,
    persist_messages: bool = False,
    request_id: str | None = None,
) -> AsyncGenerator[str, None]:
    """Stream SSE frames directly from the single Canonical AI Orchestrator."""
    params = parameters or {}
    model_name = str(params.get("model") or "gemini-1.5-flash")
    system_instruction = params.get("system_instruction") or params.get("system_prompt")
    raw_gen_params = params.get("generation_params")
    gen_params: dict[str, Any] = (
        raw_gen_params if isinstance(raw_gen_params, dict) else {}
    )
    try:
        temperature = float(
            params.get("temperature", gen_params.get("temperature", 0.7))
        )
    except (TypeError, ValueError):
        temperature = 0.7
    try:
        max_tokens = int(params.get("max_tokens", gen_params.get("max_tokens")) or 1024)
    except (TypeError, ValueError):
        max_tokens = 1024
    try:
        max_steps = int(params.get("max_steps") or 6)
    except (TypeError, ValueError):
        max_steps = 6
    max_steps = max(1, min(max_steps, 10))

    caller_messages = _parse_history_messages(params.get("messages"))
    combined_history = list(history_messages or []) + caller_messages

    req_id = request_id or f"chat-{uuid.uuid4().hex[:12]}"
    run_req = RunRequest(
        prompt=prompt,
        messages=combined_history,
        system_instruction=str(system_instruction) if system_instruction else None,
        model=model_name,
        temperature=max(0.0, min(temperature, 2.0)),
        max_tokens=max(1, max_tokens),
        max_steps=max_steps,
        enable_rag=bool(params.get("enable_rag", True)),
        enable_tools=bool(params.get("enable_tools", True)),
        conversation_id=conversation_id,
        source="chat",
        request_id=req_id,
        rag_context=(str(params["rag_context"]) if params.get("rag_context") else None),
        dynamic_context=(
            str(params["dynamic_context"]) if params.get("dynamic_context") else None
        ),
        response_format=params.get("response_format"),
        cache_parameters=params or None,
        stream_tokens=True,
    )
    exec_ctx = ToolExecutionContext(
        tenant_context=context,
        bearer_token=_extract_bearer_token(request),
        correlation_id=context.correlation_id,
        conversation_id=conversation_id,
    )

    if persist_messages and conv_uuid is not None:
        await _persist_message(
            context.tenant_id,
            conv_uuid,
            role="user",
            content=prompt,
            request_id=req_id,
        )

    async def _client_disconnected() -> bool:
        if request is None:
            return False
        try:
            return bool(await request.is_disconnected())
        except Exception:
            return False

    assistant_chunks: list[str] = []
    citations: list[dict[str, Any]] = []
    telemetry: dict[str, Any] | None = None
    is_edge = bool(request and verify_internal_perimeter_secret(request))

    async for event in get_orchestrator().run_stream(
        run_req,
        exec_ctx,
        reservation=reservation,
        cancel_check=_client_disconnected,
        bypass_cache=is_edge,
    ):
        if event.event == "token":
            chunk = event.data.get("content") or event.data.get("delta") or ""
            if chunk:
                assistant_chunks.append(str(chunk))
        elif event.event == "citation":
            citations.append(dict(event.data))
        elif event.event == "telemetry":
            telemetry = dict(event.data)
        elif event.event == "done" and persist_messages and conv_uuid is not None:
            assistant_text = "".join(assistant_chunks).strip()
            if assistant_text:
                await _persist_message(
                    context.tenant_id,
                    conv_uuid,
                    role="assistant",
                    content=assistant_text,
                    citations_json=citations or None,
                    telemetry_json=telemetry,
                    request_id=req_id,
                )
        yield event.to_sse()


@router.post(
    "/stream",
    response_class=StreamingResponse,
    status_code=status.HTTP_200_OK,
    summary="Real-time Chat SSE Stream",
    description=(
        "Stream real-time responses from the Canonical AI Orchestrator "
        "via Server-Sent Events (SSE), persisting turns to PostgreSQL."
    ),
    tags=["Chat"],
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "Real-time Server-Sent Events (SSE) stream",
        }
    },
)
async def chat_stream_endpoint(
    payload: ChatStreamRequest,
    request: Request,
    context: TenantContext = Depends(get_current_tenant),
) -> StreamingResponse:
    """Enforce rate limits, persistence ownership, and budget reservation, then stream."""
    await enforce_rate_limit(request, context.tenant_id)

    params = dict(payload.parameters or {})
    if payload.messages and "messages" not in params:
        params["messages"] = payload.messages

    conv_uuid, conv_id = _resolve_conversation_uuid(
        context.tenant_id, context.user_id, payload.conversation_id
    )
    stream_model = str(params.get("model") or "gemini-1.5-flash")
    prior_history = await _prepare_conversation(
        context.tenant_id,
        context.user_id,
        conv_uuid,
        payload.prompt,
        stream_model,
    )

    all_history = prior_history + _parse_history_messages(params.get("messages"))
    est_input = TokenAccounting.calculate_envelope_tokens(
        messages=all_history,
        system_instruction=params.get("system_instruction")
        or params.get("system_prompt"),
        user_query=payload.prompt,
        model=stream_model,
    )
    try:
        est_completion = int(params.get("max_tokens") or 1024)
    except (TypeError, ValueError):
        est_completion = 1024
    est_cost = calculate_baseline_cost(
        model=stream_model,
        raw_input_tokens=est_input,
        output_tokens=est_completion,
    )
    reservation, deny_msg = await get_budget_manager().reserve_budget(
        context.tenant_id,
        estimated_tokens=est_input + est_completion,
        estimated_cost_usd=est_cost,
    )
    if reservation is None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=deny_msg or "Token budget quota exceeded",
        )

    req_id = (
        getattr(request.state, "correlation_id", None)
        or f"chat-{uuid.uuid4().hex[:12]}"
    )
    return StreamingResponse(
        generate_chat_stream(
            prompt=payload.prompt,
            context=context,
            conversation_id=conv_id,
            request=request,
            parameters=params,
            reservation=reservation,
            history_messages=prior_history,
            conv_uuid=conv_uuid,
            persist_messages=True,
            request_id=req_id,
        ),
        media_type="text/event-stream",
        headers=streaming_sse_headers(context),
    )
