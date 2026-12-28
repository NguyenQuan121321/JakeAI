"""Unit tests for canonical structured output parsing utility."""

import inspect

from app.core import structured_output
from app.core.structured_output import extract_json_dict


def test_case_1_raw_json_object() -> None:
    raw = '{"action": "plan", "steps": ["step1", "step2"], "status": "ok"}'
    assert extract_json_dict(raw) == {
        "action": "plan",
        "steps": ["step1", "step2"],
        "status": "ok",
    }


def test_case_2_fenced_json_block() -> None:
    text = 'Here:\n```json\n{"action": "finish", "output": "ok"}\n```\nDone.'
    assert extract_json_dict(text) == {"action": "finish", "output": "ok"}


def test_case_3_generic_fenced_block() -> None:
    text = 'Plan:\n```\n{"task_id": "task_123", "goal": "calculate"}\n```'
    assert extract_json_dict(text) == {"task_id": "task_123", "goal": "calculate"}


def test_case_4_embedded_json_object() -> None:
    text = 'Decided: {"action": "execute", "target": "calc"}. Done.'
    assert extract_json_dict(text) == {"action": "execute", "target": "calc"}


def test_case_5_empty_and_whitespace() -> None:
    assert extract_json_dict("") is None
    assert extract_json_dict("   \n\t  \r  ") is None


def test_case_6_malformed_and_non_dict() -> None:
    assert extract_json_dict('{"action": "plan", "unclosed') is None
    assert extract_json_dict('[{"action": "plan"}]') is None
    assert extract_json_dict('"just a string"') is None
    assert extract_json_dict("12345") is None
    assert extract_json_dict("true") is None
    assert extract_json_dict("null") is None
    assert extract_json_dict('```json\n{"action": "finish"}') is None


def test_case_7_multiple_blocks_and_prose_braces() -> None:
    text = 'First:\n```json\n{"block": 1}\n```\nSecond:\n```json\n{"block": 2}\n```'
    assert extract_json_dict(text) == {"block": 1}

    prose = 'Note: {env} active. Result: {"selected": "ok"} done.'
    assert extract_json_dict(prose) == {"selected": "ok"}


def test_case_8_no_broad_exceptions() -> None:
    source = inspect.getsource(structured_output)
    assert "except Exception" not in source
    assert "except BaseException" not in source
    assert "# noqa: B110" not in source
    assert "# nosec" not in source
