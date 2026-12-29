"""Canonical data contracts for the JakeAI v1.0 AI Orchestrator."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from app.core.sse import format_sse_event
from app.providers.base import ChatMessage  # noqa: TC001

if TYPE_CHECKING:
    from app.core.context import TenantContext


class RunStatus(StrEnum):
    """Canonical lifecycle states matching agent_runs.status SQL CHECK constraint."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Return True when no further state transitions are permitted."""
        return self in (
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        )


class ToolCallRecord(BaseModel):
    """Structured tool execution trace emitted via SSE and persisted in SQL."""

    step: int = Field(..., ge=1)
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    status: Literal["started", "completed", "failed"]
    duration_ms: int = Field(default=0, ge=0)
    result_preview: str | None = None
    error: str | None = None


class CitationRecord(BaseModel):
    """Verified RAG citation anchored strictly to a retrieved tenant chunk."""

    index: int = Field(..., ge=1)
    document_id: str
    source: str
    snippet: str
    score: float
    chunk_id: str | None = None
    tenant_id: str


class OrchestratorEvent(BaseModel):
    """SSE event emitted by the canonical Orchestrator per SPEC_CROSS_REPO_CONTRACT."""

    event: Literal[
        "status",
        "tool_call",
        "citation",
        "token",
        "telemetry",
        "error",
        "done",
    ]
    data: dict[str, Any] = Field(default_factory=dict)

    def to_sse(self) -> str:
        """Serialize into a W3C Server-Sent Event frame."""
        return format_sse_event(self.event, self.data)


class RunRequest(BaseModel):
    """Unified input envelope for both interactive chat and durable agent runs."""

    prompt: str = Field(..., min_length=1, max_length=10000)
    messages: list[ChatMessage] = Field(default_factory=list)
    system_instruction: str | None = None
    model: str = "gemini-1.5-flash"
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1)
    max_steps: int = Field(default=6, ge=1, le=10)
    timeout_seconds: float | None = Field(default=None, gt=0)
    enable_rag: bool = True
    enable_tools: bool = True
    conversation_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    source: Literal["chat", "agent"] = "chat"
    request_id: str | None = None
    rag_context: str | None = None
    dynamic_context: str | None = None
    response_format: Any = None
    cache_parameters: dict[str, Any] | None = None
    stream_tokens: bool = True


class StepSummary(BaseModel):
    """Public DTO representing one persisted agent_run_steps row."""

    id: str
    step_index: int
    kind: str
    tool_name: str | None = None
    args_json: dict[str, Any] | None = None
    result_preview: str | None = None
    status: str
    duration_ms: int = 0
    created_at: str


class RunSummary(BaseModel):
    """Public DTO representing one durable agent_runs row."""

    run_id: str
    task_id: str
    tenant_id: str
    owner_user_id: str
    user_id: str
    conversation_id: str | None = None
    title: str
    prompt: str
    model: str | None = None
    status: RunStatus
    final_output: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    tokens_consumed: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    cancel_requested: bool = False
    request_id: str | None = None
    steps: list[StepSummary] = Field(default_factory=list)
    created_at: str
    completed_at: str | None = None


class TaskSummary(BaseModel):
    """Public DTO representing an agent task backed by agent_runs."""

    task_id: str
    run_id: str | None = None
    tenant_id: str
    user_id: str
    goal: str
    title: str
    status: RunStatus
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class RunListResponse(BaseModel):
    """Paginated response for GET /api/v1/agent/runs."""

    items: list[RunSummary] = Field(default_factory=list)
    total: int = 0
    limit: int = 20
    offset: int = 0


@dataclass
class ToolExecutionContext:
    """Transient request-scoped execution context for orchestrator tools.

    IMPORTANT: ``bearer_token`` is kept in memory solely for forwarding the
    authenticated user's own JWT to FinnApiGo IAM endpoints. It is excluded
    from repr and must NEVER be persisted to SQL, logs, ledger, or SSE.
    """

    tenant_context: TenantContext
    bearer_token: str | None = field(default=None, repr=False)
    correlation_id: str = ""
    run_id: str | None = None
    conversation_id: str | None = None
