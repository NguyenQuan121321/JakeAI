"""Parameterized OpenAI-compatible LLM provider adapter.

Consolidates OpenAI, OpenRouter, Groq, DeepSeek, and local OpenAI-compatible
runtimes (Ollama, vLLM, LM Studio, LocalAI) into one implementation with:
- Strict per-provider extra_params allowlisting (zero internal flag leakage)
- Real SSE streaming with stream_options: {"include_usage": true}
- Authoritative token/cost telemetry on both complete() and final stream chunk
- Typed ProviderError normalization with Retry-After support
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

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
    format_openai_chat_messages,
)
from app.providers.errors import (
    ProviderAuthenticationError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    normalize_provider_error,
)

_DEFAULT_SYSTEM = (
    "You are JakeAI, an enterprise AI orchestration assistant. "
    "Respond helpfully, concisely, and professionally in the same language as the user's prompt."
)


def _extract_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    with contextlib.suppress(ValueError):
        return float(raw)
    return None


class OpenAICompatibleAdapter(LLMProvider):
    """Reusable adapter for any OpenAI-compatible /chat/completions endpoint."""

    def __init__(
        self,
        provider_name: str,
        base_url: str,
        api_key_env: str | None = None,
        default_headers: dict[str, str] | None = None,
        *,
        allowed_extra_params: frozenset[str] | None = None,
        model_normalizer: Callable[[str], str] | None = None,
        default_model: str | None = None,
        require_api_key: bool = True,
        supports_prompt_cache: bool = False,
        min_cache_tokens: int = 1024,
        context_limit: int = 128_000,
        concurrency_limit: int | None = None,
        input_pricing: float | None = None,
        output_pricing: float | None = None,
    ) -> None:
        self.provider_name = provider_name
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.default_headers = dict(default_headers or {})
        self._allowed_extra_params: frozenset[str] = (
            allowed_extra_params
            if allowed_extra_params is not None
            else frozenset(
                {
                    "top_p",
                    "n",
                    "stop",
                    "presence_penalty",
                    "frequency_penalty",
                    "tool_choice",
                    "parallel_tool_calls",
                    "stream_options",
                }
            )
        )
        self._model_normalizer = model_normalizer
        self.default_model = default_model
        self.require_api_key = require_api_key
        self.supports_prompt_cache = supports_prompt_cache
        self.min_cache_tokens = min_cache_tokens
        self.context_limit = context_limit
        self.input_pricing = input_pricing
        self.output_pricing = output_pricing
        self._semaphore = (
            asyncio.Semaphore(concurrency_limit)
            if concurrency_limit is not None
            else None
        )
        self._is_healthy: bool = True
        self._last_health_check: float = 0.0
        self._health_cache_ttl: float = 15.0

    def capabilities(self, model: str) -> ModelCapabilities:
        if self.input_pricing is not None and self.output_pricing is not None:
            return ModelCapabilities(
                provider=self.provider_name,
                model=model or self.default_model or self.provider_name,
                context_window=self.context_limit,
                supports_streaming=True,
                supports_tools=True,
                supports_json=True,
                supports_prompt_cache=self.supports_prompt_cache,
                supports_embeddings=False,
                supports_reasoning=False,
                input_pricing=self.input_pricing,
                output_pricing=self.output_pricing,
                cache_pricing=self.input_pricing,
                cache_write_pricing=self.input_pricing,
                min_cache_tokens=self.min_cache_tokens,
            )
        return ModelCapabilityCatalog.get(model, provider=self.provider_name)

    async def check_health(self, client: httpx.AsyncClient | None = None) -> bool:
        """Probe OpenAI-compatible endpoint health with bounded cache TTL."""
        now = time.time()
        if (now - self._last_health_check) < self._health_cache_ttl:
            return self._is_healthy

        probe_urls = [f"{self.base_url}/models", f"{self.base_url}/health"]
        owns_client = client is None
        http_client = client or httpx.AsyncClient(timeout=1.5)
        try:
            for url in probe_urls:
                try:
                    resp = await http_client.get(url)
                    if resp.status_code in (200, 404):
                        self._is_healthy = True
                        self._last_health_check = now
                        return True
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    continue
            self._is_healthy = False
            self._last_health_check = now
            return False
        except Exception:
            self._is_healthy = False
            self._last_health_check = now
            return False
        finally:
            if owns_client:
                await http_client.aclose()

    def _chat_url(self) -> str:
        return f"{self.base_url}/chat/completions"

    async def _resolve_api_key(self, request: ProviderRequest) -> str | None:
        if request.api_key:
            return protect_credential(request.api_key)
        if not self.require_api_key:
            return None
        byok_mgr = get_byok_manager()
        key = await byok_mgr.get_decrypted_key(request.tenant_id, self.provider_name)
        if key:
            return key
        if self.api_key_env:
            settings = get_settings()
            platform_key = getattr(settings, self.api_key_env, None) or os.environ.get(
                self.api_key_env
            )
            if platform_key:
                return protect_credential(str(platform_key))
        raise ProviderAuthenticationError(
            message=(
                f"No {self.provider_name} API key configured "
                "(neither tenant BYOK nor platform default)"
            ),
            provider=self.provider_name,
            model=request.model,
        )

    def _resolve_model(self, requested_model: str) -> str:
        if self._model_normalizer is not None:
            return self._model_normalizer(requested_model)
        return requested_model or self.default_model or ""

    def _prepare_payload(
        self, request: ProviderRequest, stream: bool = False
    ) -> tuple[dict[str, str], dict[str, Any]]:
        default_system = request.system_instruction or _DEFAULT_SYSTEM
        compiled = request.compiled_prompt
        if compiled is None:
            compiler = get_two_zone_compiler()
            compiled = compiler.compile(
                system_instruction=default_system,
                tools=request.tools,
                user_query=request.prompt,
            )

        headers = {"Content-Type": "application/json", **self.default_headers}
        if request.extra_headers:
            headers.update(request.extra_headers)

        target_model = self._resolve_model(request.model)
        messages = format_openai_chat_messages(
            request=request,
            default_system=default_system,
            compiled=compiled,
        )

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "stream": stream,
        }
        if request.tools:
            payload["tools"] = request.tools
        if request.response_format:
            if isinstance(request.response_format, str):
                payload["response_format"] = {"type": request.response_format}
            else:
                payload["response_format"] = request.response_format
        if request.extra_params:
            for k, v in request.extra_params.items():
                if k in self._allowed_extra_params:
                    payload[k] = v
        if stream and "stream_options" not in payload:
            payload["stream_options"] = {"include_usage": True}

        return headers, payload

    def _build_telemetry(
        self,
        *,
        model: str,
        usage: dict[str, Any],
        latency_ms: float,
        is_cache_eligible: bool,
        prefix_hash: str | None,
    ) -> ProviderCacheTelemetry:
        total_prompt = int(usage.get("prompt_tokens", 0) or 0)
        prompt_details = usage.get("prompt_tokens_details") or {}
        cached_tokens = int(prompt_details.get("cached_tokens", 0) or 0)
        uncached = max(0, total_prompt - cached_tokens)
        out_tokens = int(usage.get("completion_tokens", 0) or 0)

        cache_hit = cached_tokens > 0
        if not self.supports_prompt_cache:
            miss_reason = CacheMissReason.PROVIDER_UNSUPPORTED.value
            eligible = False
        elif cache_hit:
            miss_reason = CacheMissReason.NONE.value
            eligible = True
        elif total_prompt < self.min_cache_tokens and not is_cache_eligible:
            miss_reason = CacheMissReason.BELOW_MINIMUM_SIZE.value
            eligible = False
        else:
            miss_reason = CacheMissReason.COLD_START.value
            eligible = True

        if self.input_pricing is not None and self.output_pricing is not None:
            actual_cost = round(
                ((uncached * self.input_pricing) + (out_tokens * self.output_pricing))
                / 1_000_000.0,
                6,
            )
            baseline_cost = actual_cost
            savings_usd = 0.0
            savings_pct = 0.0
        else:
            costs = calculate_provider_costs(
                model=model,
                uncached_input_tokens=uncached,
                cached_input_tokens=cached_tokens,
                cache_write_tokens=0,
                output_tokens=out_tokens,
            )
            baseline_cost = costs.baseline_cost_usd
            actual_cost = costs.actual_cost_usd
            savings_usd = costs.savings_usd
            savings_pct = costs.savings_percentage

        return ProviderCacheTelemetry(
            is_cache_eligible=eligible,
            cache_hit=cache_hit,
            cached_tokens=cached_tokens,
            uncached_input_tokens=uncached,
            cache_write_tokens=0,
            output_tokens=out_tokens,
            prefix_hash=prefix_hash,
            miss_reason=miss_reason,
            provider=self.provider_name,
            model=model,
            latency_ms=round(latency_ms, 2),
            estimated_baseline_cost_usd=baseline_cost,
            actual_cost_usd=actual_cost,
            estimated_savings_usd=savings_usd,
            savings_percentage=savings_pct,
        )

    async def complete(
        self,
        request: ProviderRequest,
        client: httpx.AsyncClient | None = None,
    ) -> ProviderResponse:
        api_key = await self._resolve_api_key(request)
        headers, payload = self._prepare_payload(request, stream=False)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        compiled = request.compiled_prompt or get_two_zone_compiler().compile(
            system_instruction=request.system_instruction or "",
            tools=request.tools,
            user_query=request.prompt,
        )
        prefix_hash = compiled.static_prefix_hash if compiled.static_prefix else None
        url = self._chat_url()
        start_t = time.perf_counter()

        async def _exec(c: httpx.AsyncClient) -> ProviderResponse:
            try:
                res = await c.post(url, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                self._is_healthy = False
                raise ProviderTimeoutError(
                    message=f"Provider request timed out: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None
            except httpx.TransportError as exc:
                self._is_healthy = False
                raise ProviderUnavailableError(
                    message=f"Provider endpoint unreachable: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None

            latency = (time.perf_counter() - start_t) * 1000.0
            if res.status_code != 200:
                body: Any
                try:
                    body = res.json()
                except Exception:
                    body = res.text
                raise normalize_provider_error(
                    provider=self.provider_name,
                    status_code=res.status_code,
                    response_body=body,
                    model=payload["model"],
                    retry_after=_extract_retry_after(res.headers),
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

            self._is_healthy = True
            choices = data.get("choices", [])
            message = choices[0].get("message", {}) if choices else {}
            text_output = message.get("content") or ""
            tool_calls = message.get("tool_calls") if choices else None
            usage = data.get("usage") or {}

            telemetry = self._build_telemetry(
                model=payload["model"],
                usage=usage,
                latency_ms=latency,
                is_cache_eligible=compiled.is_cache_eligible,
                prefix_hash=prefix_hash,
            )

            return ProviderResponse(
                text=str(text_output).strip(),
                model=payload["model"],
                provider=self.provider_name,
                telemetry=telemetry,
                finish_reason=choices[0].get("finish_reason") if choices else "stop",
                raw_usage=usage,
                tool_calls=tool_calls,
            )

        async def _run() -> ProviderResponse:
            if client is not None:
                return await _exec(client)
            async with httpx.AsyncClient(timeout=30.0) as c:
                return await _exec(c)

        if self._semaphore is not None:
            async with self._semaphore:
                return await _run()
        return await _run()

    async def stream(
        self,
        request: ProviderRequest,
        client: httpx.AsyncClient | None = None,
    ) -> AsyncIterator[StreamChunk]:
        api_key = await self._resolve_api_key(request)
        headers, payload = self._prepare_payload(request, stream=True)
        headers.setdefault("Accept", "text/event-stream")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = self._chat_url()
        start_t = time.perf_counter()

        async def _stream_runner(c: httpx.AsyncClient) -> AsyncIterator[StreamChunk]:
            captured_usage: dict[str, Any] | None = None
            try:
                async with c.stream("POST", url, headers=headers, json=payload) as res:
                    if res.status_code != 200:
                        body = await res.aread()
                        raise normalize_provider_error(
                            provider=self.provider_name,
                            status_code=res.status_code,
                            response_body=body.decode(errors="replace"),
                            model=payload["model"],
                            retry_after=_extract_retry_after(res.headers),
                        )
                    self._is_healthy = True
                    async for line in res.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            event_data = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        # Capture usage before checking choices (OpenAI sends
                        # trailing usage chunk with choices=[]).
                        usage_chunk = event_data.get("usage")
                        if isinstance(usage_chunk, dict) and usage_chunk:
                            captured_usage = usage_chunk

                        choices = event_data.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})
                            content = delta.get("content", "")
                            finish = choices[0].get("finish_reason")
                            tool_chunks = delta.get("tool_calls")
                            if content or finish or tool_chunks:
                                yield StreamChunk(
                                    delta_text=content or "",
                                    model=payload["model"],
                                    provider=self.provider_name,
                                    finish_reason=finish,
                                    tool_call_chunks=tool_chunks,
                                )
            except httpx.TimeoutException as exc:
                self._is_healthy = False
                raise ProviderTimeoutError(
                    message=f"Provider stream timed out: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None
            except httpx.TransportError as exc:
                self._is_healthy = False
                raise ProviderUnavailableError(
                    message=f"Provider stream endpoint unreachable: {exc}",
                    provider=self.provider_name,
                    model=payload["model"],
                    raw_error=exc,
                ) from None

            if captured_usage is not None:
                latency = (time.perf_counter() - start_t) * 1000.0
                telemetry = self._build_telemetry(
                    model=payload["model"],
                    usage=captured_usage,
                    latency_ms=latency,
                    is_cache_eligible=False,
                    prefix_hash=None,
                )
                yield StreamChunk(
                    delta_text="",
                    model=payload["model"],
                    provider=self.provider_name,
                    finish_reason=None,
                    telemetry=telemetry,
                )

        async def _guarded() -> AsyncIterator[StreamChunk]:
            if client is not None:
                async for chunk in _stream_runner(client):
                    yield chunk
            else:
                async with httpx.AsyncClient(timeout=60.0) as c:
                    async for chunk in _stream_runner(c):
                        yield chunk

        if self._semaphore is not None:
            async with self._semaphore:
                async for chunk in _guarded():
                    yield chunk
        else:
            async for chunk in _guarded():
                yield chunk


# ---------------------------------------------------------------------------
# Provider presets (thin subclasses configuring OpenAICompatibleAdapter)
# ---------------------------------------------------------------------------


class OpenAIAdapter(OpenAICompatibleAdapter):
    """Preset OpenAI-compatible adapter for OpenAI GPT/o-series models."""

    _ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset(
        {
            "top_p",
            "n",
            "stop",
            "presence_penalty",
            "frequency_penalty",
            "logit_bias",
            "user",
            "seed",
            "tool_choice",
            "parallel_tool_calls",
            "stream_options",
            "max_completion_tokens",
            "reasoning_effort",
            "metadata",
            "service_tier",
            "store",
            "logprobs",
            "top_logprobs",
        }
    )

    def __init__(self) -> None:
        super().__init__(
            provider_name="openai",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            allowed_extra_params=self._ALLOWED_EXTRA_PARAMS,
            model_normalizer=lambda m: (
                m if any(k in m.lower() for k in ("gpt", "o1", "o3")) else "gpt-4o-mini"
            ),
            default_model="gpt-4o-mini",
            supports_prompt_cache=True,
            min_cache_tokens=1024,
        )


class OpenRouterAdapter(OpenAICompatibleAdapter):
    """Preset OpenAI-compatible adapter for OpenRouter aggregator."""

    _ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset(
        {
            "top_p",
            "top_k",
            "n",
            "stop",
            "presence_penalty",
            "frequency_penalty",
            "repetition_penalty",
            "min_p",
            "top_a",
            "logit_bias",
            "user",
            "seed",
            "tool_choice",
            "parallel_tool_calls",
            "stream_options",
            "transforms",
            "models",
            "route",
            "provider",
            "reasoning",
            "usage",
            "logprobs",
            "top_logprobs",
        }
    )

    def __init__(self) -> None:
        super().__init__(
            provider_name="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
            default_headers={
                "HTTP-Referer": "https://jakeai.local",
                "X-Title": "JakeAI Platform",
            },
            allowed_extra_params=self._ALLOWED_EXTRA_PARAMS,
            model_normalizer=lambda m: m if "/" in m else f"openai/{m}",
            default_model="openrouter/auto",
            supports_prompt_cache=False,
            min_cache_tokens=0,
        )


class GroqAdapter(OpenAICompatibleAdapter):
    """Preset OpenAI-compatible adapter for Groq LPU models."""

    _ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset(
        {
            "top_p",
            "n",
            "stop",
            "presence_penalty",
            "frequency_penalty",
            "user",
            "seed",
            "tool_choice",
            "parallel_tool_calls",
            "stream_options",
            "max_completion_tokens",
            "reasoning_format",
            "service_tier",
        }
    )

    def __init__(self) -> None:
        super().__init__(
            provider_name="groq",
            base_url="https://api.groq.com/openai/v1",
            api_key_env="GROQ_API_KEY",
            allowed_extra_params=self._ALLOWED_EXTRA_PARAMS,
            model_normalizer=lambda m: (
                m if "llama" in m.lower() else "llama-3.3-70b-versatile"
            ),
            default_model="llama-3.3-70b-versatile",
            supports_prompt_cache=False,
            min_cache_tokens=0,
        )


class DeepSeekAdapter(OpenAICompatibleAdapter):
    """Preset OpenAI-compatible adapter for DeepSeek models."""

    _ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset(
        {
            "top_p",
            "stop",
            "presence_penalty",
            "frequency_penalty",
            "tool_choice",
            "stream_options",
            "logprobs",
            "top_logprobs",
        }
    )

    def __init__(self) -> None:
        super().__init__(
            provider_name="deepseek",
            base_url="https://api.deepseek.com",
            api_key_env="DEEPSEEK_API_KEY",
            allowed_extra_params=self._ALLOWED_EXTRA_PARAMS,
            model_normalizer=lambda m: (
                m if "deepseek" in m.lower() else "deepseek-chat"
            ),
            default_model="deepseek-chat",
            supports_prompt_cache=True,
            min_cache_tokens=64,
        )


class LocalModelAdapter(OpenAICompatibleAdapter):
    """Preset OpenAI-compatible adapter for self-hosted Ollama/vLLM/LM Studio engines."""

    def __init__(
        self,
        endpoint: str | None = None,
        model_name: str | None = None,
        context_limit: int | None = None,
        concurrency_limit: int | None = None,
        input_pricing: float | None = None,
        output_pricing: float | None = None,
    ) -> None:
        settings = get_settings()
        super().__init__(
            provider_name="local",
            base_url=(endpoint or settings.LOCAL_MODEL_ENDPOINT).rstrip("/"),
            api_key_env=None,
            default_headers={"Accept": "application/json"},
            default_model=model_name or settings.LOCAL_MODEL_NAME,
            require_api_key=False,
            supports_prompt_cache=False,
            min_cache_tokens=0,
            context_limit=context_limit or settings.LOCAL_MODEL_CONTEXT_LIMIT,
            concurrency_limit=(
                concurrency_limit or settings.LOCAL_MODEL_CONCURRENCY_LIMIT
            ),
            input_pricing=(
                input_pricing
                if input_pricing is not None
                else settings.LOCAL_MODEL_INPUT_PRICING
            ),
            output_pricing=(
                output_pricing
                if output_pricing is not None
                else settings.LOCAL_MODEL_OUTPUT_PRICING
            ),
        )
        self.endpoint = self.base_url
