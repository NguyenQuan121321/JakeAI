"""Wire-level tests ensuring internal flags never leak into vendor HTTP payloads."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.core.config import Settings
from app.core.llm_provider import call_upstream_llm_detailed
from app.optimizer.two_zone_compiler import TwoZonePromptCompiler
from app.providers.anthropic import AnthropicAdapter
from app.providers.base import ProviderRequest
from app.providers.deepseek import DeepSeekAdapter
from app.providers.gemini import GeminiAdapter
from app.providers.groq import GroqAdapter
from app.providers.openai import OpenAIAdapter
from app.providers.openrouter import OpenRouterAdapter

_FORBIDDEN_KEYS = {
    "prompt_cache_enabled",
    "cost_aware",
    "model_routing",
    "internal_debug",
}

_RealAsyncClient = httpx.AsyncClient


def _ok_response(provider: str, *, stream: bool = False) -> httpx.Response:
    if stream:
        if provider == "anthropic":
            body = 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n'
        elif provider == "gemini":
            body = 'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}\n\n'
        else:
            body = (
                'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode("utf-8"),
        )

    if provider == "anthropic":
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 2,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        )
    if provider == "gemini":
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 2,
                    "cachedContentTokenCount": 0,
                },
            },
        )
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        },
    )


@pytest.mark.parametrize(
    ("adapter_cls", "model", "allowed_key", "allowed_value"),
    [
        (OpenAIAdapter, "gpt-4o-mini", "top_p", 0.9),
        (AnthropicAdapter, "claude-3-5-sonnet", "stop_sequences", ["END"]),
        (
            GeminiAdapter,
            "gemini-2.0-flash",
            "safetySettings",
            [{"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"}],
        ),
        (GroqAdapter, "llama-3.3-70b-versatile", "top_p", 0.8),
        (DeepSeekAdapter, "deepseek-chat", "top_p", 0.85),
        (OpenRouterAdapter, "openrouter/auto", "top_p", 0.75),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_vendor_payload_strips_internal_keys_and_keeps_allowlisted(
    adapter_cls: type[Any],
    model: str,
    allowed_key: str,
    allowed_value: Any,
    stream: bool,
) -> None:
    adapter = adapter_cls()
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return _ok_response(adapter.provider_name, stream=stream)

    req = ProviderRequest(
        model=model,
        prompt="hello",
        api_key="synthetic-provider-key-123456",
        prompt_cache_enabled=True,
        extra_params={
            "prompt_cache_enabled": True,
            "cost_aware": True,
            "model_routing": "cheap",
            "internal_debug": "should-be-stripped",
            allowed_key: allowed_value,
        },
    )

    async with _RealAsyncClient(transport=httpx.MockTransport(handler)) as client:
        if stream:
            chunks = [c async for c in adapter.stream(req, client=client)]
            assert chunks
        else:
            resp = await adapter.complete(req, client=client)
            assert resp.text == "ok"

    assert len(captured) == 1
    body = captured[0]
    assert not (_FORBIDDEN_KEYS & set(body.keys()))
    assert body[allowed_key] == allowed_value


async def test_call_upstream_llm_detailed_does_not_leak_prompt_cache_flag() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return _ok_response("openai", stream=False)

    transport = httpx.MockTransport(handler)
    with (
        patch(
            "app.core.llm_provider.httpx.AsyncClient",
            lambda *args, **kwargs: _RealAsyncClient(transport=transport),
        ),
        patch("app.core.llm_provider.get_settings") as mock_settings,
    ):
        settings = Settings()
        settings.OPENAI_API_KEY = "sk-synthetic-openai-key"
        settings.PROVIDER_PROMPT_CACHE_ENABLED = True
        mock_settings.return_value = settings

        res = await call_upstream_llm_detailed(prompt="Hello", model="gpt-4o-mini")

    assert res is not None
    assert len(captured) == 1
    assert "prompt_cache_enabled" not in captured[0]


async def test_anthropic_prompt_cache_flag_sets_cache_control_without_payload_leak() -> (
    None
):
    compiler = TwoZonePromptCompiler(min_cache_tokens=20)
    compiled = compiler.compile(
        system_instruction="Static enterprise policy rules " * 20,
        user_query="Summarize status",
    )
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return _ok_response("anthropic", stream=False)

    req = ProviderRequest(
        model="claude-3-5-sonnet",
        prompt="Summarize status",
        api_key="sk-ant-synthetic-key-123456",
        compiled_prompt=compiled,
        prompt_cache_enabled=True,
    )
    async with _RealAsyncClient(transport=httpx.MockTransport(handler)) as client:
        resp = await AnthropicAdapter().complete(req, client=client)

    assert resp.text == "ok"
    assert len(captured) == 1
    assert "prompt_cache_enabled" not in captured[0]
    assert captured[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
