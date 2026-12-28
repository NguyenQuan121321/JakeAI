"""Unit tests for the safe AST-based calculator tool (zero eval())."""

from __future__ import annotations

import pytest

from app.core.context import TenantContext
from app.orchestrator.models import ToolExecutionContext
from app.orchestrator.tools import get_tool_registry, safe_evaluate_arithmetic


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("10 * 5 + 2", 52),
        ("(100 - 25) / 3", 25.0),
        ("17 // 5", 3),
        ("17 % 5", 2),
        ("2 ** 10", 1024),
        ("-5 + +8", 3),
        ("2.5 * 4", 10.0),
    ],
)
async def test_calculator_evaluates_safe_arithmetic(
    expr: str, expected: int | float
) -> None:
    ctx = ToolExecutionContext(
        tenant_context=TenantContext(tenant_id="tenant-calc", user_id="1")
    )
    res = await get_tool_registry().execute("calculator", {"expression": expr}, ctx)
    assert res.success is True
    assert res.output["result"] == expected


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "   ",
        "2 ** 101",
        "9 ** 9 ** 9",
        "2 ^ 3",
        "__import__('os').system('echo pwn')",
        "open('/etc/passwd').read()",
        "abs(-1)",
        "x + 1",
        "'a' + 'b'",
        "True + 1",
        "1 / 0",
        "1" * 300,
        " + ".join(["1"] * 40),
        "-" * 20 + "1",
    ],
)
async def test_calculator_rejects_unsafe_or_invalid_expressions(bad_expr: str) -> None:
    ctx = ToolExecutionContext(
        tenant_context=TenantContext(tenant_id="tenant-calc", user_id="1")
    )
    res = await get_tool_registry().execute("calculator", {"expression": bad_expr}, ctx)
    assert res.success is False
    assert res.error


def test_safe_evaluate_arithmetic_rejects_complex_and_bool() -> None:
    with pytest.raises(ValueError):
        safe_evaluate_arithmetic("True")
    with pytest.raises(ValueError):
        safe_evaluate_arithmetic("1j + 2")
