"""Google Gemini LLM Provider Adapter with native tools, response_format, and usage telemetry."""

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
    format_gemini_chat_contents,
)
from app.providers.errors import (
    ProviderAuthenticationError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    normalize_provider_error,
)


def _convert_tools_to_gemini(
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert OpenAI-style function tool schemas or native Gemini declarations."""
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        if "functionDeclarations" in tool:
            declarations.extend(tool["functionDeclarations"])
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        decl: dict[str, Any] = {
            "name": fn["name"],
            "description": fn.get("description", ""),
        }
        params = fn.get("parameters") or fn.get("input_schema")
        if isinstance(params, dict) and params:
            decl["parameters"] = params
        declarations.append(decl)
    if not declarations:
        return []
    return [{"functionDeclarations": declarations}]


def _apply_response_format(
    generation_config: dict[str, Any],
    response_format: dict[str, Any] | str,
) -> None:
    """Map OpenAI-style response_format to Gemini generationConfig fields."""
    if isinstance(response_format, str):
        if response_format.strip().lower() in ("json", "json_object"):
            generation_config["responseMimeType"] = "application/json"
        return

    fmt_type = str(response_format.get("type", "")).lower()
    if fmt_type == "json_object":
        generation_config["responseMimeType"] = "application/json"
    elif fmt_type == "json_schema":
        generation_config["responseMimeType"] = "application/json"
        schema_wrapper = response_format.get("json_schema")
        schema = (
            schema_wrapper.get("schema")
            if isinstance(schema_wrapper, dict)
            else response_format.get("schema")
        )
        if isinstance(schema, dict):
            generation_config["responseSchema"] = schema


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
            or "You are JakeAI, an enterprise AI orchestration assistant. "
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

        # Preserve requested Gemini model names verbatim (never rewrite to gemini-flash-latest).
        gemini_model = (
            request.model.strip()
            if "gemini" in request.model.lower()
            else "gemini-2.0-flash"
        )

        generation_config: dict[str, Any] = {
            "temperature": request.temperature,
            "maxOutputTokens": request.max_tokens,
        }
        if request.response_format:
            _apply_response_format(generation_config, request.response_format)

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_text:
            payload["systemInstruction"] = {"parts": [{"text": system_text}]}
        if request.tools:
            gemini_tools = _convert_tools_to_gemini(request.tools)
            if gemini_tools:
                payload["tools"] = gemini_tools
        if request.extra_params:
            for k, v in request.extra_params.items():
                if k in self._ALLOWED_EXTRA_PARAMS:
                    payload[k] = v

        return gemini_model, payload

    def _build_telemetry(
        self,
        *,
        model_name: str,
        usage_meta: dict[str, Any],
        latency_ms: float,
        prefix_hash: str | None = None,
    ) -> ProviderCacheTelemetry:
        min_cache_tokens = self.capabilities(model_name).min_cache_tokens
        prompt_count = int(usage_meta.get("promptTokenCount", 0) or 0)
        cached_count = int(usage_meta.get("cachedContentTokenCount", 0) or 0)
        uncached = max(0, prompt_count - cached_count)
        out_tokens = int(usage_meta.get("candidatesTokenCount", 0) or 0)

        cache_hit = cached_count > 0
        miss_reason = CacheMissReason.NONE.value
        if not cache_hit:
            if prompt_count < min_cache_tokens:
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

        return ProviderCacheTelemetry(
            is_cache_eligible=(prompt_count >= min_cache_tokens),
            cache_hit=cache_hit,
            cached_tokens=cached_count,
            uncached_input_tokens=uncached,
            cache_write_tokens=0,
            output_tokens=out_tokens,
            prefix_hash=prefix_hash,
            miss_reason=miss_reason,
            provider=self.provider_name,
            model=model_name,
            latency_ms=round(latency_ms, 2),
            estimated_baseline_cost_usd=costs.baseline_cost_usd,
            actual_cost_usd=costs.actual_cost_usd,
            estimated_savings_usd=costs.savings_usd,
            savings_percentage=costs.savings_percentage,
        )

    @staticmethod
    def _extract_parts(
        parts: list[dict[str, Any]],
    ) -> tuple[str, list[dict[str, Any]]]:
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for idx, part in enumerate(parts):
            if part.get("text"):
                text_parts.append(str(part["text"]))
            elif "functionCall" in part:
                fc = part["functionCall"]
                tool_calls.append(
                    {
                        "id": f"gemini_call_{idx}",
                        "type": "function",
                        "function": {
                            "name": fc.get("name", ""),
                            "arguments": json.dumps(fc.get("args") or {}),
                        },
                    }
                )
        return "".join(text_parts), tool_calls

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
                body: Any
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
            tool_calls: list[dict[str, Any]] = []
            finish_reason = "stop"
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts:
                    text_output, tool_calls = self._extract_parts(parts)
                    text_output = text_output.strip()
                finish_reason = candidates[0].get("finishReason", "stop").lower()

            usage_meta = data.get("usageMetadata") or {}
            telemetry = self._build_telemetry(
                model_name=model_name,
                usage_meta=usage_meta,
                latency_ms=latency,
                prefix_hash=prefix_hash,
            )

            return ProviderResponse(
                text=text_output,
                model=model_name,
                provider=self.provider_name,
                telemetry=telemetry,
                finish_reason=finish_reason,
                raw_usage={
                    "prompt_tokens": telemetry.uncached_input_tokens
                    + telemetry.cached_tokens,
                    "completion_tokens": telemetry.output_tokens,
                    "cached_tokens": telemetry.cached_tokens,
                },
                tool_calls=tool_calls or None,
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
        start_t = time.perf_counter()

        async def _stream_runner(c: httpx.AsyncClient) -> AsyncIterator[StreamChunk]:
            last_usage_meta: dict[str, Any] | None = None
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
                        if not line.startswith("data: "):
                            continue
                        data_str = line[6:].strip()
                        try:
                            event_data = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        usage_meta = event_data.get("usageMetadata")
                        if isinstance(usage_meta, dict) and usage_meta:
                            last_usage_meta = usage_meta

                        candidates = event_data.get("candidates", [])
                        if candidates:
                            parts = candidates[0].get("content", {}).get("parts", [])
                            text_chunk, tool_calls = (
                                self._extract_parts(parts) if parts else ("", [])
                            )
                            finish = candidates[0].get("finishReason")
                            if text_chunk or tool_calls or finish:
                                yield StreamChunk(
                                    delta_text=text_chunk,
                                    model=model_name,
                                    provider=self.provider_name,
                                    finish_reason=finish,
                                    tool_call_chunks=tool_calls or None,
                                )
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

            if last_usage_meta is not None:
                latency = (time.perf_counter() - start_t) * 1000.0
                yield StreamChunk(
                    delta_text="",
                    model=model_name,
                    provider=self.provider_name,
                    telemetry=self._build_telemetry(
                        model_name=model_name,
                        usage_meta=last_usage_meta,
                        latency_ms=latency,
                    ),
                )

        if client is not None:
            async for chunk in _stream_runner(client):
                yield chunk
        else:
            async with httpx.AsyncClient(timeout=60.0) as c:
                async for chunk in _stream_runner(c):
                    yield chunk
