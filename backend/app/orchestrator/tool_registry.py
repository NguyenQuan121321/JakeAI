"""Single authoritative tool registry and unified ToolPolicyEngine.

Consolidates tool registration, strict Pydantic v2 argument validation, exact
permission enforcement (zero role/wildcard grants), argument safety scanning,
and per-tool timeout bounds into one module.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.context import TenantContext
    from app.orchestrator.models import ToolExecutionContext

logger = logging.getLogger(__name__)

# Dangerous shell/command injection patterns
_DANGEROUS_PATTERNS = [
    re.compile(r"\brm\s+-(?:[a-zA-Z]*[rf][a-zA-Z]*)\b", re.IGNORECASE),
    re.compile(r"\bmkfs(?:\.\w+)?\b", re.IGNORECASE),
    re.compile(r"\bdd\s+if=", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\|:&\s*\}\s*;", re.IGNORECASE),
    re.compile(r"\bcurl\b.*\|\s*(?:bash|sh|zsh|dash)", re.IGNORECASE),
    re.compile(r"\bwget\b.*\|\s*(?:bash|sh|zsh|dash)", re.IGNORECASE),
    re.compile(r"\|\s*(?:bash|sh|zsh|dash)\b", re.IGNORECASE),
    re.compile(r">\s*/dev/(?:sd[a-z]|nvme|zero|null)", re.IGNORECASE),
    re.compile(r"\b(?:nc|netcat|ncat)\b.*-e\s+/\w+", re.IGNORECASE),
    re.compile(r"(?:bash|sh)\s+-i\s+>&", re.IGNORECASE),
    re.compile(r"/dev/tcp/\d+", re.IGNORECASE),
    re.compile(r"\bchmod\s+(?:-R\s+)?777\s+/", re.IGNORECASE),
    re.compile(
        r"\b(?:cat|head|tail|less|more)\s+/etc/(?:shadow|sudoers)\b",
        re.IGNORECASE,
    ),
]

_SENSITIVE_PATHS = [
    re.compile(r"/etc/(?:passwd|shadow|sudoers|master\.passwd)", re.IGNORECASE),
    re.compile(r"/proc/(?:self|\d+)/(?:environ|cmdline|mem)", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])\.ssh(?:[\\/]|$)", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])id_rsa(?:[\\/]|$)", re.IGNORECASE),
    re.compile(r"[a-z]:\\windows\\(?:system32|win\.ini|system\.ini)", re.IGNORECASE),
    re.compile(r"\\system32\\config\\sam", re.IGNORECASE),
]


class ToolResult(BaseModel):
    """Normalized outcome of executing one orchestrator tool."""

    success: bool
    output: Any = None
    error: str | None = None
    duration_ms: int = Field(default=0, ge=0)
    retrieved_chunks: list[dict[str, Any]] = Field(default_factory=list)


class ToolPolicyDecision(BaseModel):
    """Outcome of evaluating ToolPolicyEngine against a proposed invocation."""

    allowed: bool
    reason: str


@dataclass(frozen=True)
class ToolDefinition:
    """Registered tool specification backed by a strict Pydantic v2 args model."""

    name: str
    description: str
    args_model: type[BaseModel]
    required_permissions: tuple[str, ...]
    timeout_seconds: float
    handler: Callable[[Any, ToolExecutionContext], Awaitable[ToolResult]]

    def to_openai_schema(self) -> dict[str, Any]:
        """Export OpenAI-compatible function calling schema."""
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }


def _extract_strings(obj: Any) -> list[str]:
    res: list[str] = []
    if isinstance(obj, str):
        res.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            res.extend(_extract_strings(k))
            res.extend(_extract_strings(v))
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            res.extend(_extract_strings(item))
    return res


def _contains_bool_for_int(model: type[BaseModel], arguments: dict[str, Any]) -> bool:
    """Reject Python bool values supplied for integer-typed Pydantic fields."""
    schema = model.model_json_schema()
    props = schema.get("properties", {})
    for key, val in arguments.items():
        if isinstance(val, bool) and props.get(key, {}).get("type") == "integer":
            return True
    return False


class ToolPolicyEngine:
    """Unified authorization and argument-safety gate (replaces rbac_guard.py)."""

    @staticmethod
    def evaluate(
        tool: ToolDefinition | None,
        arguments: dict[str, Any],
        context: TenantContext,
    ) -> ToolPolicyDecision:
        """Fail-closed check enforcing exact perms and safe argument content."""
        if tool is None:
            return ToolPolicyDecision(
                allowed=False,
                reason="Forbidden: unknown or unregistered tool.",
            )

        # Exact permission grants only — roles and wildcards NEVER confer access.
        missing = [
            perm
            for perm in tool.required_permissions
            if not context.has_permission(perm)
        ]
        if missing:
            return ToolPolicyDecision(
                allowed=False,
                reason=f"Forbidden: missing exact permissions: {missing}",
            )

        # Skip argument path/shell scanning for calculator? No — scan all tools uniformly
        # (valid math never hits null bytes, traversal, sensitive paths, or shell pipes).
        all_targets = [*_extract_strings(arguments), str(arguments)]
        for raw_val in all_targets:
            if "\x00" in raw_val or "%00" in raw_val or "\\x00" in raw_val:
                return ToolPolicyDecision(
                    allowed=False,
                    reason="Policy violation: null byte injection detected.",
                )
            try:
                decoded_val = urllib.parse.unquote(urllib.parse.unquote(raw_val))
            except Exception:
                decoded_val = raw_val
            norm_val = decoded_val.replace("\\", "/")

            if ".." in decoded_val or ".." in norm_val:
                return ToolPolicyDecision(
                    allowed=False,
                    reason="Policy violation: path traversal argument detected.",
                )

            for sensitive in _SENSITIVE_PATHS:
                if (
                    sensitive.search(decoded_val)
                    or sensitive.search(norm_val)
                    or sensitive.search(raw_val)
                ):
                    return ToolPolicyDecision(
                        allowed=False,
                        reason="Policy violation: sensitive path access detected.",
                    )

            for pattern in _DANGEROUS_PATTERNS:
                if (
                    pattern.search(decoded_val)
                    or pattern.search(norm_val)
                    or pattern.search(raw_val)
                ):
                    return ToolPolicyDecision(
                        allowed=False,
                        reason="Policy violation: dangerous shell argument detected.",
                    )

        return ToolPolicyDecision(allowed=True, reason="Authorized")


class ToolRegistry:
    """Single canonical tool registry for the JakeAI AI Orchestrator."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        """Register or replace a tool definition."""
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        """Retrieve a tool definition by exact name."""
        return self._tools.get(name)

    def list_tools(self) -> list[ToolDefinition]:
        """Return all registered tool definitions."""
        return list(self._tools.values())

    def discover(self, context: TenantContext) -> list[ToolDefinition]:
        """Return tools permitted for the caller's exact signed permissions."""
        return [
            tool
            for tool in self._tools.values()
            if all(context.has_permission(p) for p in tool.required_permissions)
        ]

    def to_openai_tools(
        self,
        context: TenantContext,
        *,
        exclude: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Export OpenAI-style tool schemas permitted for the caller."""
        return [
            tool.to_openai_schema()
            for tool in self.discover(context)
            if tool.name not in exclude
        ]

    def validate_args(
        self,
        tool_name: str,
        arguments: Any,
    ) -> tuple[BaseModel | None, str | None]:
        """Validate raw arguments strictly against the tool's Pydantic v2 schema."""
        tool = self.get(tool_name)
        if tool is None:
            return None, f"Tool '{tool_name}' not found in registry."
        if not isinstance(arguments, dict):
            return None, "Invalid arguments: expected dictionary."
        if _contains_bool_for_int(tool.args_model, arguments):
            return (
                None,
                "Invalid arguments: boolean is not permitted for integer field.",
            )
        try:
            validated = tool.args_model.model_validate(arguments)
            return validated, None
        except ValidationError as exc:
            first_err = exc.errors()[0] if exc.errors() else {"msg": str(exc)}
            loc = ".".join(str(p) for p in first_err.get("loc", ()))
            msg = str(first_err.get("msg", "validation failed"))
            detail = f"{loc}: {msg}" if loc else msg
            return None, f"Invalid arguments for '{tool_name}': {detail}"

    async def execute(
        self,
        tool_name: str,
        arguments: Any,
        exec_ctx: ToolExecutionContext,
    ) -> ToolResult:
        """Authorize, validate, and execute a tool within its timeout budget."""
        start = time.perf_counter()
        tool = self.get(tool_name)

        if tool is None:
            return ToolResult(
                success=False,
                error=f"Forbidden: unknown or unregistered tool '{tool_name}'.",
                duration_ms=int((time.perf_counter() - start) * 1000),
            )

        if not isinstance(arguments, dict):
            return ToolResult(
                success=False,
                error="Invalid arguments: expected dictionary.",
                duration_ms=int((time.perf_counter() - start) * 1000),
            )

        decision = ToolPolicyEngine.evaluate(
            tool=tool,
            arguments=arguments,
            context=exec_ctx.tenant_context,
        )
        if not decision.allowed:
            return ToolResult(
                success=False,
                error=decision.reason,
                duration_ms=int((time.perf_counter() - start) * 1000),
            )

        validated, err = self.validate_args(tool_name, arguments)
        if err is not None or validated is None:
            return ToolResult(
                success=False,
                error=err or "Argument validation failed.",
                duration_ms=int((time.perf_counter() - start) * 1000),
            )

        try:
            result = await asyncio.wait_for(
                tool.handler(validated, exec_ctx),
                timeout=tool.timeout_seconds,
            )
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            result.duration_ms = max(result.duration_ms, elapsed_ms)
            return result
        except TimeoutError:
            return ToolResult(
                success=False,
                output={
                    "error": "tool_timeout",
                    "timeout_seconds": tool.timeout_seconds,
                },
                error=f"Tool '{tool_name}' timed out after {tool.timeout_seconds}s.",
                duration_ms=int((time.perf_counter() - start) * 1000),
            )
        except Exception as exc:
            logger.warning("Tool '%s' failed: %s", tool_name, type(exc).__name__)
            return ToolResult(
                success=False,
                output={"error": type(exc).__name__},
                error=f"Tool '{tool_name}' execution failed: {type(exc).__name__}",
                duration_ms=int((time.perf_counter() - start) * 1000),
            )
