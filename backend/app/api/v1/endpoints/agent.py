"""Canonical AI Orchestrator REST and SSE endpoints (/api/v1/agent/*)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.core.rate_limiter import rate_limit_dependency
from app.core.security import get_current_tenant
from app.core.sse import streaming_sse_headers
from app.orchestrator.models import (
    RunListResponse,
    RunStatus,
    RunSummary,
    TaskSummary,
)
from app.orchestrator.run_manager import get_run_manager

if TYPE_CHECKING:
    from app.core.context import TenantContext

router = APIRouter(dependencies=[Depends(rate_limit_dependency)])


class CreateTaskRequest(BaseModel):
    """Payload to create a new durable orchestrator task/run record."""

    goal: str = Field(
        ...,
        min_length=1,
        max_length=10000,
        description="Target objective or problem statement",
    )
    title: str | None = Field(
        default=None,
        max_length=200,
        description="Optional short display title",
    )
    model: str | None = Field(
        default=None,
        max_length=128,
        description="Optional preferred model name",
    )
    conversation_id: str | None = Field(
        default=None,
        max_length=128,
        description="Optional linked conversation UUID",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional task metadata",
    )


class CreateRunRequest(BaseModel):
    """Payload to start an orchestrator run for an existing task."""

    max_steps: int | None = Field(
        default=None,
        ge=1,
        le=10,
        description="Maximum ReAct / tool steps (default 6, hard cap 10)",
    )
    max_iterations: int | None = Field(
        default=None,
        ge=1,
        le=10,
        description="Backward-compatible alias for max_steps",
    )
    model: str | None = Field(
        default=None,
        max_length=128,
        description="Optional model override for this run",
    )
    async_execution: bool = Field(
        default=True,
        description="Whether to execute in the background",
    )


def _extract_bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        return token or None
    return None


@router.post("/tasks", response_model=TaskSummary, status_code=status.HTTP_201_CREATED)
async def create_task(
    payload: CreateTaskRequest,
    request: Request,
    context: TenantContext = Depends(get_current_tenant),
) -> TaskSummary:
    """Create a durable task/run record strictly scoped to tenant and owner."""
    manager = get_run_manager()
    return await manager.create_task(
        tenant_id=context.tenant_id,
        user_id=context.user_id,
        goal=payload.goal,
        title=payload.title,
        model=payload.model,
        conversation_id=payload.conversation_id,
        request_id=getattr(request.state, "correlation_id", None)
        or context.correlation_id,
    )


@router.get("/runs", response_model=RunListResponse)
async def list_runs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status_filter: RunStatus | None = Query(default=None, alias="status"),
    context: TenantContext = Depends(get_current_tenant),
) -> RunListResponse:
    """List durable agent runs owned by the authenticated user (paginated)."""
    manager = get_run_manager()
    return await manager.list_runs(
        context.tenant_id,
        context.user_id,
        limit=limit,
        offset=offset,
        status=status_filter.value if status_filter is not None else None,
    )


@router.get("/tasks/{task_id}", response_model=TaskSummary)
async def get_task(
    task_id: str,
    context: TenantContext = Depends(get_current_tenant),
) -> TaskSummary:
    """Retrieve a durable task strictly owned by caller and tenant."""
    manager = get_run_manager()
    task = await manager.get_task(context.tenant_id, context.user_id, task_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    return task


@router.post(
    "/tasks/{task_id}/runs",
    response_model=RunSummary,
    status_code=status.HTTP_201_CREATED,
)
async def start_run(
    task_id: str,
    payload: CreateRunRequest,
    request: Request,
    context: TenantContext = Depends(get_current_tenant),
) -> RunSummary:
    """Execute a task via the single Canonical AI Orchestrator."""
    manager = get_run_manager()
    steps = (
        payload.max_steps if payload.max_steps is not None else payload.max_iterations
    )
    run = await manager.start_run(
        task_id,
        context,
        bearer_token=_extract_bearer_token(request),
        max_steps=steps,
        model=payload.model,
        async_execution=payload.async_execution,
        request_id=getattr(request.state, "correlation_id", None)
        or context.correlation_id,
    )
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    return run


@router.get("/tasks/{task_id}/runs/{run_id}", response_model=RunSummary)
async def get_run(
    task_id: str,
    run_id: str,
    context: TenantContext = Depends(get_current_tenant),
) -> RunSummary:
    """Retrieve run status, token/cost totals, and persisted step traces from SQL."""
    manager = get_run_manager()
    run = await manager.get_run(context.tenant_id, context.user_id, task_id, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    return run


@router.get(
    "/tasks/{task_id}/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "Real-time or replayed SSE stream of orchestrator events",
        }
    },
)
async def stream_run_events(
    task_id: str,
    run_id: str,
    context: TenantContext = Depends(get_current_tenant),
) -> StreamingResponse:
    """Stream live SSE events or replay persisted agent_run_steps when terminal."""
    manager = get_run_manager()
    run = await manager.get_run(context.tenant_id, context.user_id, task_id, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    return StreamingResponse(
        manager.stream_run_events(context.tenant_id, context.user_id, task_id, run_id),
        media_type="text/event-stream",
        headers=streaming_sse_headers(context),
    )


@router.post("/tasks/{task_id}/runs/{run_id}/cancel", response_model=RunSummary)
async def cancel_run(
    task_id: str,
    run_id: str,
    context: TenantContext = Depends(get_current_tenant),
) -> RunSummary:
    """Cooperatively cancel an in-flight run (sets cancel_requested in SQL)."""
    manager = get_run_manager()
    run = await manager.cancel_run(context.tenant_id, context.user_id, task_id, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    return run
