"""Google Gemini LLM Provider Adapter with Context Caching Telemetry.

Owns:
1. Credential injection (BYOK tenant key with platform key fallback).
2. Request translation to Google Generative Language schema.
3. Response & SSE streaming translation.
4. Telemetry extraction (cachedContentTokenCount, promptTokenCount, candidatesTokenCount).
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
from app.optimizer.provider_cache_policy import (
    CacheMissReason,
    get_provider_cache_policy,
)
from app.optimizer.provider_pricing import calculate_provider_costs
from app.optimizer.two_zone_compiler import get_two_zone_compiler
from app.providers.base import (
    LLMProvider,
    ModelCapabilities,
    ModelCapabilityCatalog,
    ProviderCacheTelemetry,
    ProviderRequest,
    ProviderResponse,
    StreamChunk,
    format_gemini_chat_contents,
)
from app.providers.errors import (
    ProviderAuthenticationError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    normalize_provider_error,
)


class GeminiAdapter(LLMProvider):
    """Production adapter for Google Gemini models."""

    provider_name: str = "gemini"
    _ALLOWED_EXTRA_PARAMS: frozenset[str] = frozenset(
        {
            "safetySettings",
            "tools",
            "toolConfig",
            "cachedContent",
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
        if settings.GEMINI_API_KEY:
            return protect_credential(settings.GEMINI_API_KEY)
        raise ProviderAuthenticationError(
            message="No Google Gemini API key configured (neither tenant BYOK nor platform default)",
            provider=self.provider_name,
            model=request.model,
        )

    def _prepare_payload(self, request: ProviderRequest) -> tuple[str, dict[str, Any]]:
        default_system = (
            request.system_instruction
            or "You are JakeAI, an enterprise financial and operational AI companion. "
            "Respond helpfully, concisely, and professionally in the same language as the user's prompt."
        )

        compiled = request.compiled_prompt
        if compiled is None:
            compiler = get_two_zone_compiler()
            compiled = compiler.compile(
                system_instruction=default_system,
                tools=request.tools,
                user_query=request.prompt,
            )

        system_text, contents = format_gemini_chat_contents(
            request=request,
            default_system=default_system,
            compiled=compiled,
        )

        gemini_model = (
            request.model
            if "gemini" in request.model.lower()
            else "gemini-flash-latest"
        )
        if gemini_model in ("gemini-1.5-flash", "gemini-2.5-flash"):
            gemini_model = "gemini-flash-latest"

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": request.temperature,
                "maxOutputTokens": request.max_tokens,
            },
        }
        if system_text:
            payload["systemInstruction"] = {"parts": [{"text": system_text}]}
        if request.extra_params:
            for k, v in request.extra_params.items():
                if k in self._ALLOWED_EXTRA_PARAMS:
                    payload[k] = v

        return gemini_model, payload

    async def complete(
        self,
        request: ProviderRequest,
        client: httpx.AsyncClient | None = None,
    ) -> ProviderResponse:
        gemini_key = await self._resolve_api_key(request)
        model_name, payload = self._prepare_payload(request)

        compiled = request.compiled_prompt or get_two_zone_compiler().compile(
            system_instruction=request.system_instruction or "",
            tools=request.tools,
            user_query=request.prompt,
        )
        policy = get_provider_cache_policy(model_name)
        prefix_hash = compiled.static_prefix_hash if compiled.static_prefix else None

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={gemini_key}"
        )
        start_t = time.perf_counter()

        async def _exec(c: httpx.AsyncClient) -> ProviderResponse:
            try:
                res = await c.post(url, json=payload)
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(
                    message=f"Provider request timed out: {exc}",
                    provider=self.provider_name,
                    model=model_name,
                    raw_error=exc,
                ) from None
            except httpx.TransportError as exc:
                raise ProviderUnavailableError(
                    message=f"Provider endpoint unreachable: {exc}",
                    provider=self.provider_name,
                    model=model_name,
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
                    model=model_name,
                )

            try:
                data = res.json()
            except Exception as exc:
                raise ProviderUnavailableError(
                    message=f"Provider returned a malformed JSON response: {exc}",
                    provider=self.provider_name,
                    model=model_name,
                    status_code=res.status_code,
                    raw_error=exc,
                ) from None
            candidates = data.get("candidates", [])
            text_output = ""
            finish_reason = "stop"
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts:
                    text_output = str(parts[0].get("text", "")).strip()
                finish_reason = candidates[0].get("finishReason", "stop").lower()

            usage_meta = data.get("usageMetadata", {})
            prompt_count = usage_meta.get("promptTokenCount", 0)
            cached_count = usage_meta.get("cachedContentTokenCount", 0)
            uncached = max(0, prompt_count - cached_count)
            out_tokens = usage_meta.get("candidatesTokenCount", 0)

            cache_hit = cached_count > 0
            miss_reason = CacheMissReason.NONE.value
            if not cache_hit:
                if prompt_count < policy.min_cache_tokens:
                    miss_reason = CacheMissReason.BELOW_MINIMUM_SIZE.value
                else:
                    miss_reason = CacheMissReason.COLD_START.value

            costs = calculate_provider_costs(
                model=model_name,
                uncached_input_tokens=uncached,
                cached_input_tokens=cached_count,
                cache_write_tokens=0,
                output_tokens=out_tokens,
            )

            telemetry = ProviderCacheTelemetry(
                is_cache_eligible=(prompt_count >= policy.min_cache_tokens),
                cache_hit=cache_hit,
                cached_tokens=cached_count,
                uncached_input_tokens=uncached,
                cache_write_tokens=0,
                output_tokens=out_tokens,
                prefix_hash=prefix_hash,
                miss_reason=miss_reason,
                provider=self.provider_name,
                model=model_name,
                latency_ms=round(latency, 2),
                estimated_baseline_cost_usd=costs.baseline_cost_usd,
                actual_cost_usd=costs.actual_cost_usd,
                estimated_savings_usd=costs.savings_usd,
                savings_percentage=costs.savings_percentage,
            )

            return ProviderResponse(
                text=text_output,
                model=model_name,
                provider=self.provider_name,
                telemetry=telemetry,
                finish_reason=finish_reason,
                raw_usage={
                    "prompt_tokens": prompt_count,
                    "completion_tokens": out_tokens,
                    "cached_tokens": cached_count,
                },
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
        gemini_key = await self._resolve_api_key(request)
        model_name, payload = self._prepare_payload(request)
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:streamGenerateContent?alt=sse&key={gemini_key}"
        )

        async def _stream_runner(c: httpx.AsyncClient) -> AsyncIterator[StreamChunk]:
            try:
                async with c.stream("POST", url, json=payload) as res:
                    if res.status_code != 200:
                        body = await res.aread()
                        raise normalize_provider_error(
                            provider=self.provider_name,
                            status_code=res.status_code,
                            response_body=body.decode(errors="replace"),
                            model=model_name,
                        )
                    async for line in res.aiter_lines():
                        if line.startswith("data: "):
                            data_str = line[6:].strip()
                            try:
                                event_data = json.loads(data_str)
                                candidates = event_data.get("candidates", [])
                                if candidates:
                                    parts = (
                                        candidates[0]
                                        .get("content", {})
                                        .get("parts", [])
                                    )
                                    if parts:
                                        text_chunk = parts[0].get("text", "")
                                        finish = candidates[0].get("finishReason")
                                        yield StreamChunk(
                                            delta_text=text_chunk,
                                            model=model_name,
                                            provider=self.provider_name,
                                            finish_reason=finish,
                                        )
                            except json.JSONDecodeError:
                                continue
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(
                    message=f"Provider stream timed out: {exc}",
                    provider=self.provider_name,
                    model=model_name,
                    raw_error=exc,
                ) from None
            except httpx.TransportError as exc:
                raise ProviderUnavailableError(
                    message=f"Provider stream endpoint unreachable: {exc}",
                    provider=self.provider_name,
                    model=model_name,
                    raw_error=exc,
                ) from None

        if client is not None:
            async for chunk in _stream_runner(client):
                yield chunk
        else:
            async with httpx.AsyncClient(timeout=60.0) as c:
                async for chunk in _stream_runner(c):
                    yield chunk
