"""R-ARCH-03 — Duplicate Abstractions regression suite (v1.0)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
APP_DIR = BACKEND_DIR / "app"


def _app_sources() -> dict[str, str]:
    sources: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(APP_DIR):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                p = Path(dirpath) / fn
                sources[p.relative_to(APP_DIR).as_posix()] = p.read_text(
                    encoding="utf-8"
                )
    return sources


_REDIS_HELPER_MODULES = (
    "core/rate_limiter.py",
    "finops/budget.py",
    "optimizer/semantic_cache.py",
    "rag/tasks.py",
    "services/ai_gateway.py",
)

_REDIS_PER_REQUEST_SITES = (
    "api/v1/endpoints/health.py",
    "core/security.py",
)


def test_redis_client_construction_has_single_authority() -> None:
    sources = _app_sources()
    assert "acquire_redis_client" in sources["core/redis_client.py"]
    assert "BYOKRepository" in sources["core/byok_storage.py"]
    for rel in _REDIS_HELPER_MODULES:
        assert "acquire_redis_client(" in sources[rel], rel
        assert "from_url(" not in sources[rel], rel
    for rel, src in sources.items():
        if rel in _REDIS_PER_REQUEST_SITES or rel == "core/redis_client.py":
            continue
        assert "from_url(" not in src, rel


def test_json_extraction_single_authority() -> None:
    sources = _app_sources()
    for rel in (
        "orchestrator/engine.py",
        "evals/llm_judge.py",
        "evals/rubric_evaluator.py",
        "evals/quality_oracle.py",
    ):
        assert "extract_json_dict" in sources[rel], rel
        assert '.split("```json")' not in sources[rel], rel


def test_sse_headers_defined_once() -> None:
    sources = _app_sources()
    assert sources["core/sse.py"].count("X-Accel-Buffering") == 1
    hits = sorted(
        rel
        for rel, src in sources.items()
        if "X-Accel-Buffering" in src or "streaming_sse_headers(" in src
    )
    assert hits == [
        "api/v1/endpoints/agent.py",
        "api/v1/endpoints/chat.py",
        "api/v1/endpoints/gateway.py",
        "core/sse.py",
    ]


@pytest.mark.asyncio
async def test_quota_manager_binary_client_stays_private(monkeypatch) -> None:
    from app.finops.budget import FinOpsBudgetManager
    from app.services.ai_gateway import QuotaManager

    budget = FinOpsBudgetManager()
    qm = QuotaManager(budget_manager=budget)
    sentinel = object()
    captured: dict[str, object] = {}

    async def fake_acquire(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr("app.services.ai_gateway.acquire_redis_client", fake_acquire)
    assert await qm._get_redis() is sentinel
    assert budget.redis_client is None
    assert captured["decode_responses"] is False
