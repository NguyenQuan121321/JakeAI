"""Unit tests for Redis Lua rate limiter integrity and broad route enforcement."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
import redis.asyncio as aioredis

from app.core.rate_limiter import (
    _RATELIMIT_LUA_SCRIPT,
    TokenBucketRateLimiter,
    default_rate_limiter,
)
from app.main import create_application
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt


def test_lua_script_contains_no_python_comments() -> None:
    assert "#" not in _RATELIMIT_LUA_SCRIPT
    assert "nosec" not in _RATELIMIT_LUA_SCRIPT
    assert _RATELIMIT_LUA_SCRIPT.lstrip().startswith("local key = KEYS[1]")


async def test_lua_response_error_is_raised_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    limiter = TokenBucketRateLimiter(rate_per_minute=60, burst=5, enable_redis=True)
    mock_redis = AsyncMock()
    mock_redis.eval.side_effect = aioredis.ResponseError(
        "ERR Error compiling script: unexpected symbol near '#'"
    )
    limiter._redis_client = mock_redis

    with pytest.raises(aioredis.ResponseError):
        await limiter.check("tenant-lua", "127.0.0.1")

    assert "Lua script error" in caplog.text


async def test_redis_connection_error_falls_back_to_memory() -> None:
    limiter = TokenBucketRateLimiter(rate_per_minute=60, burst=2, enable_redis=True)
    mock_redis = AsyncMock()
    mock_redis.eval.side_effect = aioredis.ConnectionError("Redis unreachable")
    limiter._redis_client = mock_redis

    allowed, remaining, _ = await limiter.check("tenant-conn", "127.0.0.1")
    assert allowed is True
    assert remaining == 1
    assert limiter.last_backend == "memory"
    assert limiter._redis_client is None


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        (
            "POST",
            "/api/v1/gateway/chat/completions",
            {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        ),
        (
            "POST",
            "/v1/chat/completions",
            {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        ),
        ("POST", "/api/v1/rag/query", {"query": "test"}),
        ("GET", "/api/v1/byok/keys", None),
        ("POST", "/api/v1/agent/tasks", {"goal": "test task"}),
        ("POST", "/api/v1/chat/stream", {"prompt": "hello"}),
    ],
)
async def test_rate_limit_enforced_across_ai_routes(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, object] | None,
) -> None:
    app = create_application()
    token = create_test_jwt(
        tenant_id="tenant-rl-http",
        permissions=FULL_TEST_PERMISSIONS,
    )
    headers = {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(
        default_rate_limiter,
        "check",
        AsyncMock(return_value=(False, 0, 5.0)),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.request(method, path, headers=headers, json=body)

    assert resp.status_code == 429, (method, path, resp.status_code, resp.text)
    assert "retry-after" in resp.headers
    assert resp.headers.get("x-ratelimit-remaining") == "0"
    assert resp.headers.get("x-ratelimit-limit") == str(default_rate_limiter.capacity)


async def test_get_redis_reacquires_when_cached_client_bound_to_other_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    limiter = TokenBucketRateLimiter(rate_per_minute=60, burst=5, enable_redis=True)

    class StaleLoopClient:
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            self._jakeai_bound_loop = loop

    other_loop = asyncio.new_event_loop()
    other_loop.close()
    stale = StaleLoopClient(other_loop)
    fresh = StaleLoopClient(asyncio.get_running_loop())
    limiter._redis_client = stale  # type: ignore[assignment]

    acquire = AsyncMock(return_value=fresh)
    monkeypatch.setattr("app.core.rate_limiter.acquire_redis_client", acquire)

    client = await limiter._get_redis()
    assert client is fresh
    acquire.assert_awaited_once()
