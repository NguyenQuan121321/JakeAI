"""Built-in safe utility tools (AST arithmetic calculator and UTC system clock)."""

from __future__ import annotations

import ast
import datetime
import operator
import time
from typing import Any

from app.agent.tools.base import Tool, ToolMetadata, ToolResult, ToolRiskLevel

_MAX_EXPR_LENGTH = 256
_MAX_AST_NODES = 64
_MAX_AST_DEPTH = 16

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


def _eval_ast_node(node: ast.AST, depth: int = 0) -> int | float:
    """Recursively evaluate a strictly allowlisted arithmetic AST node."""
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
        binary_fn = _BINARY_OPS.get(type(node.op))
        if binary_fn is None:
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}.")
        left = _eval_ast_node(node.left, depth + 1)
        right = _eval_ast_node(node.right, depth + 1)
        result = binary_fn(left, right)
        return result

    raise ValueError(f"Unsupported expression syntax: {type(node).__name__}.")


def safe_evaluate_arithmetic(expr: str) -> int | float:
    """Parse and evaluate a basic arithmetic expression without eval()."""
    if not expr or not expr.strip():
        raise ValueError("Expression must not be empty.")
    if len(expr) > _MAX_EXPR_LENGTH:
        raise ValueError(
            f"Expression exceeds maximum length of {_MAX_EXPR_LENGTH} characters."
        )
    if "**" in expr or "^" in expr:
        raise ValueError("Exponentiation operator is disabled for safety.")

    tree = ast.parse(expr, mode="eval")
    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > _MAX_AST_NODES:
        raise ValueError(
            f"Expression exceeds maximum complexity ({_MAX_AST_NODES} AST nodes)."
        )
    return _eval_ast_node(tree)


class CalculatorTool(Tool):
    """Safely evaluates basic arithmetic expressions using Python AST."""

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="calculator",
            description="Evaluates simple arithmetic expressions safely.",
            input_schema={
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "e.g. 10 * 5 + 2",
                        "minLength": 1,
                    },
                },
                "required": ["expression"],
                "additionalProperties": False,
            },
            permissions=[],
            risk_level=ToolRiskLevel.READ_ONLY,
        )

    async def execute(
        self,
        arguments: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> ToolResult:
        _ = context
        start_ts = time.time()
        expr = str(arguments.get("expression", "")).strip()

        try:
            res = safe_evaluate_arithmetic(expr)
            return ToolResult(
                success=True,
                output={"expression": expr, "result": res},
                risk_level=ToolRiskLevel.READ_ONLY,
                execution_time_ms=(time.time() - start_ts) * 1000.0,
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                error=f"Evaluation failed: {exc!s}",
                risk_level=ToolRiskLevel.READ_ONLY,
                execution_time_ms=(time.time() - start_ts) * 1000.0,
            )


class SystemTimeTool(Tool):
    """Returns current UTC date and timestamp."""

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="system_time",
            description="Returns current UTC ISO timestamp and epoch seconds.",
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            permissions=[],
            risk_level=ToolRiskLevel.READ_ONLY,
        )

    async def execute(
        self,
        arguments: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> ToolResult:
        _ = (arguments, context)
        start_ts = time.time()
        now = datetime.datetime.now(datetime.UTC)
        return ToolResult(
            success=True,
            output={"iso": now.isoformat(), "timestamp": now.timestamp()},
            risk_level=ToolRiskLevel.READ_ONLY,
            execution_time_ms=(time.time() - start_ts) * 1000.0,
        )
