"""Five real built-in tools for the JakeAI v1.0 Canonical AI Orchestrator.

Zero mock banking/ledger tools, zero eval(), zero token impersonation:
1. rag_search        — Tenant-isolated Qdrant retrieval (rag:read)
2. finn_iam_profile  — Real GET {FINNAPIGO_BASE_URL}/api/v1/auth/me (agent:execute)
3. finn_iam_sessions — Real GET {FINNAPIGO_BASE_URL}/api/v1/auth/sessions (agent:execute)
4. calculator        — Safe AST-based arithmetic evaluator (no auth required)
5. system_time       — Current UTC ISO-8601 timestamp (no auth required)
"""

from __future__ import annotations

import ast
import logging
import operator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings, resolve_finnapigo_base_url
from app.orchestrator.tool_registry import ToolDefinition, ToolRegistry, ToolResult

if TYPE_CHECKING:
    from app.orchestrator.models import ToolExecutionContext

logger = logging.getLogger(__name__)

_MAX_EXPR_LENGTH = 256
_MAX_AST_NODES = 64
_MAX_AST_DEPTH = 16
_MAX_POW_BASE = 1_000_000
_MAX_POW_EXP = 100
_MAX_SESSIONS_RETURNED = 50

_PROFILE_ALLOWLIST = (
    "id",
    "userId",
    "username",
    "email",
    "role",
    "tenantId",
    "tenant_id",
    "emailVerified",
    "mfaEnabled",
    "totpEnabled",
)

_SESSION_ALLOWLIST = (
    "id",
    "deviceName",
    "ipAddress",
    "userAgent",
    "lastActiveAt",
    "createdAt",
    "expiresAt",
    "isCurrent",
)

_BINARY_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_UNARY_OPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


# ---------------------------------------------------------------------------
# Strict Pydantic v2 argument schemas
# ---------------------------------------------------------------------------


class EmptyToolArgs(BaseModel):
    """Schema for parameterless built-in tools."""

    model_config = ConfigDict(extra="forbid")


class RagSearchArgs(BaseModel):
    """Arguments for tenant-isolated RAG retrieval."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., min_length=1, max_length=2000)
    top_k: int = Field(default=4, ge=1, le=8)


class CalculatorArgs(BaseModel):
    """Arguments for safe AST arithmetic evaluation."""

    model_config = ConfigDict(extra="forbid")
    expression: str = Field(..., min_length=1, max_length=_MAX_EXPR_LENGTH)


# ---------------------------------------------------------------------------
# Safe AST arithmetic evaluator (zero eval())
# ---------------------------------------------------------------------------


def _eval_ast_node(node: ast.AST, depth: int = 0) -> int | float:
    if depth > _MAX_AST_DEPTH:
        raise ValueError("Expression nesting depth exceeded.")

    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, depth + 1)

    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError("Only integer and floating-point literals are permitted.")
        return node.value

    if isinstance(node, ast.UnaryOp):
        unary_fn = _UNARY_OPS.get(type(node.op))
        if unary_fn is None:
            raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}.")
        operand = _eval_ast_node(node.operand, depth + 1)
        result: int | float = unary_fn(operand)
        return result

    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Pow):
            left = _eval_ast_node(node.left, depth + 1)
            right = _eval_ast_node(node.right, depth + 1)
            if abs(left) > _MAX_POW_BASE or abs(right) > _MAX_POW_EXP:
                raise ValueError("Exponentiation operands exceed safe bounds.")
            if left == 0 and right < 0:
                raise ValueError("Cannot raise zero to a negative power.")
            pow_result: int | float = left**right
            return pow_result

        binary_fn = _BINARY_OPS.get(type(node.op))
        if binary_fn is None:
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}.")
        left = _eval_ast_node(node.left, depth + 1)
        right = _eval_ast_node(node.right, depth + 1)
        res: int | float = binary_fn(left, right)
        return res

    raise ValueError(f"Unsupported expression syntax: {type(node).__name__}.")


def safe_evaluate_arithmetic(expr: str) -> int | float:
    """Safely evaluate arithmetic expressions using Python AST without eval()."""
    if not expr or not expr.strip():
        raise ValueError("Expression must not be empty.")
    if len(expr) > _MAX_EXPR_LENGTH:
        raise ValueError(
            f"Expression exceeds maximum length of {_MAX_EXPR_LENGTH} characters."
        )
    if "^" in expr:
        raise ValueError("Bitwise XOR operator is not supported.")

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid arithmetic syntax: {exc.msg}") from None

    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > _MAX_AST_NODES:
        raise ValueError(
            f"Expression exceeds maximum complexity ({_MAX_AST_NODES} AST nodes)."
        )
    return _eval_ast_node(tree)


# ---------------------------------------------------------------------------
# Injectable HTTP client factory for real FinnApiGo IAM calls
# ---------------------------------------------------------------------------


def build_iam_http_client(timeout_seconds: float) -> httpx.AsyncClient:
    """Construct an async HTTP client for FinnApiGo IAM calls (5s default)."""
    timeout = httpx.Timeout(timeout_seconds)
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


async def _call_finnapigo_get(
    path: str,
    exec_ctx: ToolExecutionContext,
) -> tuple[bool, Any, str | None]:
    """Forward the authenticated user's own Bearer JWT to a FinnApiGo GET route."""
    token = exec_ctx.bearer_token
    if not token:
        return (
            False,
            {"error": "missing_user_token", "status_code": 401},
            "Authenticated user Bearer token is required for IAM lookup.",
        )

    settings = get_settings()
    base_url = resolve_finnapigo_base_url(settings)
    if not base_url:
        return (
            False,
            {"error": "finnapigo_unconfigured", "status_code": 503},
            "FINNAPIGO_BASE_URL is not configured.",
        )

    url = f"{base_url}{path}"
    timeout_s = float(getattr(settings, "IAM_TOOL_TIMEOUT_SECONDS", 5.0))
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "X-Correlation-ID": exec_ctx.correlation_id
        or exec_ctx.tenant_context.correlation_id,
    }

    try:
        async with build_iam_http_client(timeout_s) as client:
            resp = await client.get(url, headers=headers)
    except httpx.TimeoutException:
        return (
            False,
            {"error": "iam_timeout", "status_code": 504},
            f"FinnApiGo request to {path} timed out after {timeout_s}s.",
        )
    except httpx.HTTPError as exc:
        logger.debug("FinnApiGo IAM request failed (%s): %s", path, type(exc).__name__)
        return (
            False,
            {"error": "iam_unreachable", "status_code": 503},
            f"FinnApiGo IAM service unreachable: {type(exc).__name__}",
        )

    if resp.status_code != 200:
        return (
            False,
            {"error": f"iam_http_{resp.status_code}", "status_code": resp.status_code},
            f"FinnApiGo returned HTTP {resp.status_code} for {path}.",
        )

    try:
        body = resp.json()
    except ValueError:
        return (
            False,
            {"error": "iam_invalid_json", "status_code": 502},
            f"FinnApiGo returned invalid JSON for {path}.",
        )

    data = body.get("data", body) if isinstance(body, dict) else body
    return True, data, None


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


async def _handle_rag_search(
    args: RagSearchArgs,
    exec_ctx: ToolExecutionContext,
) -> ToolResult:
    from app.rag.retriever import get_hybrid_retriever

    tenant_id = exec_ctx.tenant_context.tenant_id
    retriever = get_hybrid_retriever()
    result = await retriever.retrieve(
        query=args.query,
        tenant_id=tenant_id,
        top_k=args.top_k,
    )
    # Defense-in-depth strict tenant post-filter.
    chunks: list[dict[str, Any]] = []
    for chunk in result.chunks:
        if chunk.tenant_id != tenant_id:
            continue
        meta = chunk.metadata if isinstance(chunk.metadata, dict) else {}
        chunks.append(
            {
                "chunk_id": chunk.chunk_id,
                "document_id": str(meta.get("document_id") or chunk.chunk_id),
                "source": chunk.source or "unknown",
                "content": chunk.content,
                "snippet": chunk.content[:300],
                "score": round(float(chunk.score), 4),
                "tenant_id": chunk.tenant_id,
            }
        )
    return ToolResult(
        success=True,
        output={
            "query": args.query,
            "count": len(chunks),
            "chunks": chunks,
        },
        retrieved_chunks=chunks,
    )


async def _handle_finn_iam_profile(
    _args: EmptyToolArgs,
    exec_ctx: ToolExecutionContext,
) -> ToolResult:
    ok, data, error = await _call_finnapigo_get("/api/v1/auth/me", exec_ctx)
    if not ok:
        return ToolResult(success=False, output=data, error=error)
    if not isinstance(data, dict):
        return ToolResult(
            success=False,
            output={"error": "iam_unexpected_payload", "status_code": 502},
            error="Unexpected profile payload format from FinnApiGo.",
        )
    sanitized = {k: data[k] for k in _PROFILE_ALLOWLIST if k in data}
    return ToolResult(success=True, output=sanitized)


async def _handle_finn_iam_sessions(
    _args: EmptyToolArgs,
    exec_ctx: ToolExecutionContext,
) -> ToolResult:
    ok, data, error = await _call_finnapigo_get("/api/v1/auth/sessions", exec_ctx)
    if not ok:
        return ToolResult(success=False, output=data, error=error)
    raw_sessions: Any = data.get("sessions", []) if isinstance(data, dict) else data
    if not isinstance(raw_sessions, list):
        return ToolResult(
            success=False,
            output={"error": "iam_unexpected_payload", "status_code": 502},
            error="Unexpected sessions payload format from FinnApiGo.",
        )
    sanitized: list[dict[str, Any]] = []
    for item in raw_sessions[:_MAX_SESSIONS_RETURNED]:
        if isinstance(item, dict):
            sanitized.append({k: item[k] for k in _SESSION_ALLOWLIST if k in item})
    return ToolResult(
        success=True,
        output={"count": len(sanitized), "sessions": sanitized},
    )


async def _handle_calculator(
    args: CalculatorArgs,
    _exec_ctx: ToolExecutionContext,
) -> ToolResult:
    try:
        value = safe_evaluate_arithmetic(args.expression)
        return ToolResult(
            success=True,
            output={"expression": args.expression, "result": value},
        )
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        return ToolResult(
            success=False,
            output={"error": str(exc)},
            error=f"Evaluation failed: {exc}",
        )


async def _handle_system_time(
    _args: EmptyToolArgs,
    _exec_ctx: ToolExecutionContext,
) -> ToolResult:
    now = datetime.now(UTC)
    return ToolResult(
        success=True,
        output={
            "utc_iso": now.isoformat().replace("+00:00", "Z"),
            "timestamp": now.timestamp(),
        },
    )


def build_builtin_tools() -> list[ToolDefinition]:
    """Return the exact 5 real v1.0 built-in tools."""
    settings = get_settings()
    rag_timeout = float(getattr(settings, "ORCHESTRATOR_TOOL_TIMEOUT_SECONDS", 10.0))
    iam_timeout = float(getattr(settings, "IAM_TOOL_TIMEOUT_SECONDS", 5.0))
    return [
        ToolDefinition(
            name="rag_search",
            description=(
                "Search the authenticated tenant's indexed knowledge base documents "
                "and return relevant passages with source metadata."
            ),
            args_model=RagSearchArgs,
            required_permissions=("rag:read",),
            timeout_seconds=rag_timeout,
            handler=_handle_rag_search,
        ),
        ToolDefinition(
            name="finn_iam_profile",
            description=(
                "Retrieve the authenticated user's real IAM profile from FinnApiGo "
                "(user ID, username, email, role, tenant, verification, MFA status)."
            ),
            args_model=EmptyToolArgs,
            required_permissions=("agent:execute",),
            timeout_seconds=iam_timeout,
            handler=_handle_finn_iam_profile,
        ),
        ToolDefinition(
            name="finn_iam_sessions",
            description=(
                "List the authenticated user's active sessions from FinnApiGo "
                "(device name, IP address, last active timestamp, expiry)."
            ),
            args_model=EmptyToolArgs,
            required_permissions=("agent:execute",),
            timeout_seconds=iam_timeout,
            handler=_handle_finn_iam_sessions,
        ),
        ToolDefinition(
            name="calculator",
            description=(
                "Safely evaluate arithmetic expressions (+, -, *, /, //, %, **, "
                "parentheses) using an AST evaluator."
            ),
            args_model=CalculatorArgs,
            required_permissions=(),
            timeout_seconds=2.0,
            handler=_handle_calculator,
        ),
        ToolDefinition(
            name="system_time",
            description="Return the current UTC ISO-8601 timestamp and epoch seconds.",
            args_model=EmptyToolArgs,
            required_permissions=(),
            timeout_seconds=1.0,
            handler=_handle_system_time,
        ),
    ]


def create_default_tool_registry() -> ToolRegistry:
    """Instantiate the canonical registry with the 5 real v1.0 built-in tools."""
    registry = ToolRegistry()
    for tool in build_builtin_tools():
        registry.register(tool)
    return registry


_default_tool_registry: ToolRegistry | None = None


def get_tool_registry() -> ToolRegistry:
    """Return the singleton canonical ToolRegistry."""
    global _default_tool_registry
    if _default_tool_registry is None:
        _default_tool_registry = create_default_tool_registry()
    return _default_tool_registry
