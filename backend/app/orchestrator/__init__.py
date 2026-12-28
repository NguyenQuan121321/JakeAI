"""Canonical AI Orchestrator package for JakeAI v1.0.

Single ReAct / tool-calling engine serving both POST /api/v1/chat/stream
and /api/v1/agent/* with real tools, SQL persistence, and FinOps accounting.
"""

from app.orchestrator.engine import Orchestrator, get_orchestrator
from app.orchestrator.models import (
    CitationRecord,
    OrchestratorEvent,
    RunListResponse,
    RunRequest,
    RunStatus,
    RunSummary,
    StepSummary,
    TaskSummary,
    ToolCallRecord,
    ToolExecutionContext,
)
from app.orchestrator.run_manager import RunManager, get_run_manager
from app.orchestrator.tool_registry import (
    ToolDefinition,
    ToolPolicyDecision,
    ToolPolicyEngine,
    ToolRegistry,
    ToolResult,
)
from app.orchestrator.tools import (
    create_default_tool_registry,
    get_tool_registry,
)
from app.orchestrator.verifier import OrchestratorVerifier, VerificationOutcome

__all__ = [
    "CitationRecord",
    "Orchestrator",
    "OrchestratorEvent",
    "OrchestratorVerifier",
    "RunListResponse",
    "RunManager",
    "RunRequest",
    "RunStatus",
    "RunSummary",
    "StepSummary",
    "TaskSummary",
    "ToolCallRecord",
    "ToolDefinition",
    "ToolExecutionContext",
    "ToolPolicyDecision",
    "ToolPolicyEngine",
    "ToolRegistry",
    "ToolResult",
    "VerificationOutcome",
    "create_default_tool_registry",
    "get_orchestrator",
    "get_run_manager",
    "get_tool_registry",
]
