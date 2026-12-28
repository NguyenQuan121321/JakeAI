"""Anthropic Claude LLM Provider Adapter with Tier 5 Prompt Caching.

Owns:
1. Credential injection (BYOK tenant key with platform key fallback).
2. Request translation with explicit ephemeral cache_control breakpoints on Zone 1 static prefixes.
3. Response & SSE streaming translation.
4. Telemetry extraction (cache_read_input_tokens, cache_creation_input_tokens).
5. Error normalization into typed ProviderErrors with zero credential leakage.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from app.core.byok import get_byok_manager
from app.core.config import get_settings
from app.core.credential_redaction import protect_credential
from app.optimizer.provider_pricing import calculate_provider_costs
from app.optimizer.two_zone_compiler import get_two_zone_compiler
from app.providers.base import (
    CacheMissReason,
    LLMProvider,
    ModelCapabilities,
    ModelCapabilityCatalog,
    ProviderCacheTelemetry,
    ProviderRequest,
    ProviderResponse,
    StreamChunk,
    format_anthropic_chat_messages,
)
from app.providers.errors import (
    ProviderAuthenticationError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    normalize_provider_error,
)


def _convert_tools_to_anthropic(
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize OpenAI-style function tool schemas to Anthropic Messages format."""
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if "input_schema" in tool and "name" in tool:
            converted.append(tool)
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        schema = fn.get("parameters") or fn.get("input_schema") or {"type": "object"}
        converted.append(
            {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": schema,
            }
        )
    return converted


class AnthropicAdapter(LLMProvider):
    """Production adapter for Anthropic Claude models."""

    provider_name: str = "anthropic"
    _ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset(
        {
            "top_p",
            "top_k",
            "stop_sequences",
            "metadata",
            "tool_choice",
            "thinking",
        }
    )

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilityCatalog.get(model, provider=self.provider_name)

    async def _resolve_api_key(self, request: ProviderRequest) -> str:
        if request.api_key:
            return protect_credential(request.api_key)
        byok_mgr = get_byok_manager()
        key = await byok_mgr.get_decrypted_key(request.tenant_id, self.provider_name)
        if key:
            return key
        settings = get_settings()
        if settings.ANTHROPIC_API_KEY:
            return protect_credential(settings.ANTHROPIC_API_KEY)
        raise ProviderAuthenticationError(
            message="No Anthropic API key configured (neither tenant BYOK nor platform default)",
            provider=self.provider_name,
            model=request.model,
        )

    def _prepare_payload(
        self, request: ProviderRequest, stream: bool = False
    ) -> tuple[dict[str, str], dict[str, Any]]:
        settings = get_settings()
        default_system = (
            request.system_instruction
            or "You are JakeAI, an enterprise financial and operational AI companion. "
            "Respond helpfully, concisely, and professionally in the same language as the user's prompt."
        )

        anthropic_model = (
            request.model
            if "claude" in request.model.lower()
            else "claude-3-5-sonnet-20241022"
        )

        system_text, anthropic_messages = format_anthropic_chat_messages(
            request=request,
            default_system=default_system,
            compiled=request.compiled_prompt,
        )

        compiled = request.compiled_prompt
        if compiled is None:
            compiler = get_two_zone_compiler()
            compiled = compiler.compile(
                system_instruction=system_text,
                tools=request.tools,
                user_query=request.prompt,
                model=anthropic_model,
            )

        headers = {
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "prompt-caching-2024-07-31",
            "content-type": "application/json",
        }
        if request.extra_headers:
            headers.update(request.extra_headers)

        if request.prompt_cache_enabled is not None:
            cache_enabled = request.prompt_cache_enabled
        elif request.extra_params and "prompt_cache_enabled" in request.extra_params:
            cache_enabled = bool(request.extra_params["prompt_cache_enabled"])
        else:
            cache_enabled = settings.PROVIDER_PROMPT_CACHE_ENABLED
        system_blocks: list[dict[str, Any]] = []
        if compiled.is_cache_eligible and cache_enabled and system_text:
            system_blocks.append(
                {
                    "type": "text",
                    "text": system_text,
                    "cache_control": {"type": "ephemeral"},
                }
            )
        elif system_text:
            system_blocks.append({"type": "text", "text": system_text})

        payload: dict[str, Any] = {
            "model": anthropic_model,
            "system": system_blocks,
            "messages": anthropic_messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "stream": stream,
        }
        if request.tools:
            anthropic_tools = _convert_tools_to_anthropic(request.tools)
            if anthropic_tools:
                payload["tools"] = anthropic_tools
        if request.extra_params:
            for k, v in request.extra_params.items():
                if k in self._ALLOWED_EXTRA_PARAMS:
                    payload[k] = v

        return headers, payload

    async def complete(
        self,
        request: ProviderRequest,
        client: httpx.AsyncClient | None = None,
    ) -> ProviderResponse:
        api_key = await self._resolve_api_key(request)
        headers, payload = self._prepare_payload(request, stream=False)
        headers["x-api-key"] = api_key

        compiled = request.compiled_prompt or get_two_zone_compiler().compile(
            system_instruction=request.system_instruction or "",
            tools=request.tools,
            user_query=request.prompt,
        )
        prefix_hash = compiled.static_prefix_hash if compiled.static_prefix else None
        url = "https://api.anthropic.com/v1/messages"
        start_t = time.perf_counter()

        async def _exec(c: httpx.AsyncClient) -> ProviderResponse:
            try:
                res = await c.post(url, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(
                    message=f"Provider request timed out: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None
            except httpx.TransportError as exc:
                raise ProviderUnavailableError(
                    message=f"Provider endpoint unreachable: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None
            latency = (time.perf_counter() - start_t) * 1000.0

            if res.status_code != 200:
                body = None
                try:
                    body = res.json()
                except Exception:
                    body = res.text
                raise normalize_provider_error(
                    provider=self.provider_name,
                    status_code=res.status_code,
                    response_body=body,
                    model=payload["model"],
                )

            try:
                data = res.json()
            except Exception as exc:
                raise ProviderUnavailableError(
                    message=f"Provider returned a malformed JSON response: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    status_code=res.status_code,
                    raw_error=exc,
                ) from None
            content_list = data.get("content", [])
            text_output = ""
            tool_calls: list[dict[str, Any]] = []

            for block in content_list:
                btype = block.get("type")
                if btype == "text":
                    text_output += block.get("text", "")
                elif btype == "tool_use":
                    tool_calls.append(block)

            usage = data.get("usage", {})
            cache_read = usage.get("cache_read_input_tokens", 0)
            cache_write = usage.get("cache_creation_input_tokens", 0)
            uncached = usage.get("input_tokens", 0)
            out_tokens = usage.get("output_tokens", 0)

            cache_hit = cache_read > 0
            miss_reason = CacheMissReason.NONE.value
            if not cache_hit:
                if cache_write > 0:
                    miss_reason = CacheMissReason.COLD_START.value
                elif not compiled.is_cache_eligible:
                    miss_reason = CacheMissReason.BELOW_MINIMUM_SIZE.value
                else:
                    miss_reason = CacheMissReason.PREFIX_CHANGED.value

            costs = calculate_provider_costs(
                model=payload["model"],
                uncached_input_tokens=uncached,
                cached_input_tokens=cache_read,
                cache_write_tokens=cache_write,
                output_tokens=out_tokens,
            )

            telemetry = ProviderCacheTelemetry(
                is_cache_eligible=compiled.is_cache_eligible,
                cache_hit=cache_hit,
                cached_tokens=cache_read,
                uncached_input_tokens=uncached,
                cache_write_tokens=cache_write,
                output_tokens=out_tokens,
                prefix_hash=prefix_hash,
                miss_reason=miss_reason,
                provider=self.provider_name,
                model=payload["model"],
                latency_ms=round(latency, 2),
                estimated_baseline_cost_usd=costs.baseline_cost_usd,
                actual_cost_usd=costs.actual_cost_usd,
                estimated_savings_usd=costs.savings_usd,
                savings_percentage=costs.savings_percentage,
            )

            return ProviderResponse(
                text=text_output.strip(),
                model=payload["model"],
                provider=self.provider_name,
                telemetry=telemetry,
                finish_reason=data.get("stop_reason") or "stop",
                raw_usage=usage,
                tool_calls=tool_calls if tool_calls else None,
            )

        if client is not None:
            return await _exec(client)
        async with httpx.AsyncClient(timeout=30.0) as c:
            return await _exec(c)

    async def stream(
        self,
        request: ProviderRequest,
        client: httpx.AsyncClient | None = None,
    ) -> AsyncIterator[StreamChunk]:
        api_key = await self._resolve_api_key(request)
        headers, payload = self._prepare_payload(request, stream=True)
        headers["x-api-key"] = api_key
        url = "https://api.anthropic.com/v1/messages"
        start_t = time.perf_counter()

        async def _stream_runner(c: httpx.AsyncClient) -> AsyncIterator[StreamChunk]:
            in_tokens = 0
            cache_read = 0
            cache_write = 0
            out_tokens = 0
            saw_usage = False
            try:
                async with c.stream("POST", url, headers=headers, json=payload) as res:
                    if res.status_code != 200:
                        body = await res.aread()
                        raise normalize_provider_error(
                            provider=self.provider_name,
                            status_code=res.status_code,
                            response_body=body.decode(errors="replace"),
                            model=payload["model"],
                        )
                    async for line in res.aiter_lines():
                        if line.startswith("data: "):
                            data_str = line[6:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                event_data = json.loads(data_str)
                                etype = event_data.get("type")
                                if etype == "message_start":
                                    usage = (
                                        event_data.get("message", {}).get("usage") or {}
                                    )
                                    if usage:
                                        saw_usage = True
                                        in_tokens = int(
                                            usage.get("input_tokens", 0) or 0
                                        )
                                        cache_read = int(
                                            usage.get("cache_read_input_tokens", 0) or 0
                                        )
                                        cache_write = int(
                                            usage.get("cache_creation_input_tokens", 0)
                                            or 0
                                        )
                                elif etype == "content_block_start":
                                    block = event_data.get("content_block", {})
                                    if block.get("type") == "tool_use":
                                        idx = int(event_data.get("index", 0) or 0)
                                        yield StreamChunk(
                                            delta_text="",
                                            model=payload["model"],
                                            provider=self.provider_name,
                                            tool_call_chunks=[
                                                {
                                                    "index": idx,
                                                    "id": block.get("id", ""),
                                                    "type": "function",
                                                    "function": {
                                                        "name": block.get("name", ""),
                                                        "arguments": "",
                                                    },
                                                }
                                            ],
                                        )
                                elif etype == "content_block_delta":
                                    delta = event_data.get("delta", {})
                                    if delta.get("type") == "text_delta":
                                        yield StreamChunk(
                                            delta_text=delta.get("text", ""),
                                            model=payload["model"],
                                            provider=self.provider_name,
                                        )
                                    elif delta.get("type") == "input_json_delta":
                                        idx = int(event_data.get("index", 0) or 0)
                                        yield StreamChunk(
                                            delta_text="",
                                            model=payload["model"],
                                            provider=self.provider_name,
                                            tool_call_chunks=[
                                                {
                                                    "index": idx,
                                                    "function": {
                                                        "arguments": delta.get(
                                                            "partial_json", ""
                                                        )
                                                    },
                                                }
                                            ],
                                        )
                                elif etype == "message_delta":
                                    usage = event_data.get("usage") or {}
                                    if usage:
                                        saw_usage = True
                                        out_tokens = int(
                                            usage.get("output_tokens", out_tokens) or 0
                                        )
                                    stop_reason = event_data.get("delta", {}).get(
                                        "stop_reason"
                                    )
                                    yield StreamChunk(
                                        delta_text="",
                                        model=payload["model"],
                                        provider=self.provider_name,
                                        finish_reason=stop_reason,
                                    )
                            except json.JSONDecodeError:
                                continue
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(
                    message=f"Provider stream timed out: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None
            except httpx.TransportError as exc:
                raise ProviderUnavailableError(
                    message=f"Provider stream endpoint unreachable: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None

            if saw_usage:
                latency = (time.perf_counter() - start_t) * 1000.0
                costs = calculate_provider_costs(
                    model=payload["model"],
                    uncached_input_tokens=in_tokens,
                    cached_input_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    output_tokens=out_tokens,
                )
                yield StreamChunk(
                    delta_text="",
                    model=payload["model"],
                    provider=self.provider_name,
                    telemetry=ProviderCacheTelemetry(
                        is_cache_eligible=(cache_read > 0 or cache_write > 0),
                        cache_hit=cache_read > 0,
                        cached_tokens=cache_read,
                        uncached_input_tokens=in_tokens,
                        cache_write_tokens=cache_write,
                        output_tokens=out_tokens,
                        provider=self.provider_name,
                        model=payload["model"],
                        latency_ms=round(latency, 2),
                        estimated_baseline_cost_usd=costs.baseline_cost_usd,
                        actual_cost_usd=costs.actual_cost_usd,
                        estimated_savings_usd=costs.savings_usd,
                        savings_percentage=costs.savings_percentage,
                    ),
                )

        if client is not None:
            async for chunk in _stream_runner(client):
                yield chunk
        else:
            async with httpx.AsyncClient(timeout=60.0) as c:
                async for chunk in _stream_runner(c):
                    yield chunk
