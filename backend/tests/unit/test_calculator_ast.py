"""Unit tests for the safe AST-based CalculatorTool (zero eval())."""

from __future__ import annotations

import pytest

from app.agent.tools.builtins.mock_tools import CalculatorTool, safe_evaluate_arithmetic


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("10 * 5 + 2", 52),
        ("(100 - 25) / 3", 25.0),
        ("17 // 5", 3),
        ("17 % 5", 2),
        ("-5 + +8", 3),
        ("2.5 * 4", 10.0),
    ],
)
async def test_calculator_evaluates_safe_arithmetic(
    expr: str, expected: int | float
) -> None:
    res = await CalculatorTool().execute({"expression": expr})
    assert res.success is True
    assert res.output["result"] == expected


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "   ",
        "2 ** 100",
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
    res = await CalculatorTool().execute({"expression": bad_expr})
    assert res.success is False
    assert res.error


def test_safe_evaluate_arithmetic_rejects_complex_and_bool() -> None:
    with pytest.raises(ValueError):
        safe_evaluate_arithmetic("True")
    with pytest.raises(ValueError):
        safe_evaluate_arithmetic("1j + 2")
