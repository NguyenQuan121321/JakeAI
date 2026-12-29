"""Core LLM Provider Interface, Protocol, and Capabilities Model.

Establishes:
1. LLMProvider protocol matching Phase 01 specifications (complete, stream, capabilities).
2. Explicit ModelCapabilities schema and catalog (no string-matching guessing for capabilities).
3. Stable ProviderRequest, ProviderResponse, and StreamChunk data contracts.
"""

from __future__ import annotations

import json
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

from app.optimizer.provider_pricing import get_model_pricing
from app.optimizer.two_zone_compiler import CompiledPrompt  # noqa: TC001


class CacheMissReason(StrEnum):
    """Fine-grained attribution for upstream provider prompt cache misses."""

    NONE = "none"
    PREFIX_TOO_SHORT = "prefix_too_short"
    BELOW_MINIMUM_SIZE = "below_minimum_size"
    PREFIX_CHANGED = "prefix_changed"
    PROVIDER_UNSUPPORTED = "provider_unsupported"
    MODEL_UNSUPPORTED = "model_unsupported"
    CACHE_EXPIRED = "cache_expired"
    TTL_EXPIRED = "ttl_expired"
    INVALID_REQUEST = "invalid_request"
    EXPLICIT_CACHE_REQUIRED = "explicit_cache_required"
    PROVIDER_REPORTED_MISS = "provider_reported_miss"
    DYNAMIC_DATA_CONTAMINATION = "dynamic_data_contamination"
    TOOL_SCHEMA_CHANGED = "tool_schema_changed"
    MODEL_CHANGED = "model_changed"
    COLD_START = "cold_start"
    UNKNOWN = "unknown"


_PROVIDER_CACHE_DEFAULTS: dict[str, tuple[bool, int]] = {
    "anthropic": (True, 1024),
    "openai": (True, 1024),
    "deepseek": (True, 64),
    "gemini": (True, 32768),
    "groq": (False, 0),
    "openrouter": (False, 0),
    "local": (False, 0),
}

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import httpx


class ProviderCacheTelemetry(BaseModel):
    """Fine-grained telemetry returned strictly from upstream provider usage metadata."""

    is_cache_eligible: bool = Field(
        default=False,
        description="Whether static prefix met minimum token size and provider policy",
    )
    cache_hit: bool = Field(
        default=False,
        description="Rule 1: ONLY True if upstream reported > 0 cached tokens",
    )
    cached_tokens: int = Field(
        default=0,
        description="Tokens read from upstream prompt cache (Anthropic cache_read, OpenAI cached_tokens)",
    )
    uncached_input_tokens: int = Field(
        default=0,
        description="Uncached input tokens processed by upstream provider",
    )
    cache_write_tokens: int = Field(
        default=0,
        description="Tokens written to upstream prompt cache (Anthropic cache_creation)",
    )
    output_tokens: int = Field(
        default=0, description="Tokens generated in upstream completion"
    )
    prefix_hash: str | None = Field(
        default=None, description="SHA-256 fingerprint of Zone 1 static prefix"
    )
    miss_reason: str = Field(
        default=CacheMissReason.NONE.value,
        description="Attribution reason for provider cache miss",
    )
    provider: str = Field(default="unknown")
    model: str = Field(default="unknown")
    latency_ms: float = Field(default=0.0)
    estimated_baseline_cost_usd: float = Field(default=0.0)
    actual_cost_usd: float = Field(default=0.0)
    estimated_savings_usd: float = Field(default=0.0)
    savings_percentage: float = Field(default=0.0)


class UpstreamLLMResponse(BaseModel):
    """Comprehensive upstream response with text completion and telemetry."""

    text: str
    model: str
    provider: str
    telemetry: ProviderCacheTelemetry
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str | None = "stop"


class ModelCapabilities(BaseModel):
    """Explicit capability metadata for an upstream model.

    As required by Phase 01 Section 3:
    provider, model, context_window, supports_streaming, supports_tools,
    supports_json, supports_prompt_cache, supports_embeddings, supports_reasoning,
    input_pricing, output_pricing, cache_pricing, cache_write_pricing.
    """

    provider: str
    model: str
    context_window: int = Field(
        default=128_000, description="Maximum context window in tokens"
    )
    supports_streaming: bool = Field(
        default=True, description="Whether model supports SSE/chunk streaming"
    )
    supports_tools: bool = Field(
        default=True, description="Whether model supports function calling / tool use"
    )
    supports_json: bool = Field(
        default=True,
        description="Whether model supports JSON mode / structured outputs",
    )
    supports_prompt_cache: bool = Field(
        default=False,
        description="Whether provider prompt caching is supported for this model",
    )
    supports_embeddings: bool = Field(
        default=False, description="Whether model can produce dense vector embeddings"
    )
    supports_reasoning: bool = Field(
        default=False,
        description="Whether model has extended thinking / chain-of-thought",
    )
    input_pricing: float = Field(
        default=0.0, description="USD rate per 1,000,000 input tokens"
    )
    output_pricing: float = Field(
        default=0.0, description="USD rate per 1,000,000 output tokens"
    )
    cache_pricing: float = Field(
        default=0.0, description="USD rate per 1,000,000 cached read tokens"
    )
    cache_write_pricing: float = Field(
        default=0.0, description="USD rate per 1,000,000 cache write tokens"
    )
    min_cache_tokens: int = Field(
        default=1024,
        description="Minimum tokens required for prompt caching eligibility",
    )


class ChatMessage(BaseModel):
    """Canonical structured chat message representation."""

    role: str = Field(
        ...,
        description="Role of the message author: system, developer, user, assistant, tool",
    )
    content: str | None = Field(default="", description="Message text content")
    name: str | None = Field(
        default=None, description="Optional name/identifier for author or tool"
    )
    tool_call_id: str | None = Field(
        default=None,
        description="Tool call ID this message responds to (for role='tool')",
    )
    tool_calls: list[dict[str, Any]] | None = Field(
        default=None,
        description="Tool calls generated by assistant (for role='assistant')",
    )


class ProviderRequest(BaseModel):
    """Unified request contract passed to LLMProvider adapters."""

    model: str = Field(..., description="Target model name")
    prompt: str = Field(default="", description="User prompt or query")
    messages: list[ChatMessage] | None = Field(
        default=None, description="Optional structured conversation history"
    )
    system_instruction: str | None = Field(
        default=None, description="System instructions / prompt"
    )
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1)
    compiled_prompt: CompiledPrompt | None = Field(
        default=None, description="Optional pre-compiled two-zone prompt"
    )
    tools: list[dict[str, Any]] | None = Field(
        default=None, description="Tool definitions / functions"
    )
    tenant_id: str = Field(default="default", description="Tenant identifier for BYOK")
    api_key: str | None = Field(
        default=None,
        repr=False,
        exclude=True,
        description="Explicit decrypted key if provided; otherwise resolved by adapter",
    )
    response_format: dict[str, Any] | str | None = Field(
        default=None, description="Optional structured format / JSON schema"
    )
    extra_headers: dict[str, str] | None = Field(
        default=None, description="Provider-specific headers"
    )
    extra_params: dict[str, Any] | None = Field(
        default=None, description="Provider-specific payload overrides"
    )
    prompt_cache_enabled: bool | None = Field(
        default=None,
        exclude=True,
        description="Internal prompt caching control flag (never serialized to vendor payload)",
    )
    correlation_id: str | None = Field(
        default=None, description="Request correlation identifier (TASK OPS-04)"
    )

    @model_validator(mode="after")
    def _validate_and_sync_prompt(self) -> ProviderRequest:
        """Ensure backward compatibility between prompt and structured messages."""
        if not self.prompt and self.messages:
            last_user = next(
                (
                    m.content
                    for m in reversed(self.messages)
                    if m.role == "user" and m.content
                ),
                "",
            )
            if last_user:
                self.prompt = last_user
        if not self.system_instruction and self.messages:
            sys_msg = next(
                (
                    m.content
                    for m in self.messages
                    if m.role in ("system", "developer") and m.content
                ),
                None,
            )
            if sys_msg:
                self.system_instruction = sys_msg
        return self


def format_openai_chat_messages(
    request: ProviderRequest,
    default_system: str = "",
    compiled: CompiledPrompt | None = None,
) -> list[dict[str, Any]]:
    """Format canonical messages into OpenAI-compatible chat messages format.

    Preserves role, ordering, content, assistant turns, tool messages, and tool call IDs.
    Falls back to single-prompt representation when messages is None or empty.
    """
    if request.messages:
        messages: list[dict[str, Any]] = []
        has_system = any(m.role in ("system", "developer") for m in request.messages)
        if not has_system:
            static_sys = (
                (compiled.static_prefix if compiled else None)
                or request.system_instruction
                or default_system
            )
            if static_sys and static_sys.strip():
                messages.append({"role": "system", "content": static_sys.strip()})

        for msg in request.messages:
            if msg.role in ("system", "developer"):
                messages.append({"role": msg.role, "content": msg.content or ""})
            elif msg.role == "user":
                user_msg: dict[str, Any] = {
                    "role": "user",
                    "content": msg.content or "",
                }
                if msg.name:
                    user_msg["name"] = msg.name
                messages.append(user_msg)
            elif msg.role == "assistant":
                asst_msg: dict[str, Any] = {"role": "assistant"}
                if msg.content is not None:
                    asst_msg["content"] = msg.content
                if msg.tool_calls:
                    asst_msg["tool_calls"] = msg.tool_calls
                if msg.name:
                    asst_msg["name"] = msg.name
                messages.append(asst_msg)
            elif msg.role == "tool":
                tool_msg: dict[str, Any] = {
                    "role": "tool",
                    "content": msg.content or "",
                    "tool_call_id": msg.tool_call_id or "",
                }
                if msg.name:
                    tool_msg["name"] = msg.name
                messages.append(tool_msg)
            else:
                messages.append({"role": msg.role, "content": msg.content or ""})
        return messages

    messages = []
    static_sys = (
        (compiled.static_prefix if compiled else None)
        or request.system_instruction
        or default_system
    )
    if static_sys and static_sys.strip():
        messages.append({"role": "system", "content": static_sys.strip()})
    user_content = (compiled.dynamic_suffix if compiled else None) or request.prompt
    messages.append({"role": "user", "content": user_content})
    return messages


def format_anthropic_chat_messages(
    request: ProviderRequest,
    default_system: str = "",
    compiled: CompiledPrompt | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Format canonical messages into Anthropic Messages API format.

    Returns (system_instruction_text, messages_list).
    Anthropic requires system instructions to be passed separately from messages.
    Non-system messages alternate roles, with tool_result content blocks for tool responses.
    """
    if request.messages:
        sys_parts = [
            m.content
            for m in request.messages
            if m.role in ("system", "developer") and m.content
        ]
        if sys_parts:
            system_text = "\n\n".join(sys_parts)
        else:
            system_text = (
                (compiled.static_prefix if compiled else None)
                or request.system_instruction
                or default_system
            )

        anthropic_messages: list[dict[str, Any]] = []
        for msg in request.messages:
            if msg.role in ("system", "developer"):
                continue

            if msg.role == "assistant":
                if msg.tool_calls:
                    blocks: list[dict[str, Any]] = []
                    if msg.content:
                        blocks.append({"type": "text", "text": msg.content})
                    for tc in msg.tool_calls:
                        if tc.get("type") == "tool_use":
                            blocks.append(tc)
                        else:
                            fn_name = tc.get("function", {}).get("name", "") or tc.get(
                                "name", ""
                            )
                            args = tc.get("function", {}).get(
                                "arguments", {}
                            ) or tc.get("arguments", {})
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    args = {"raw": args}
                            blocks.append(
                                {
                                    "type": "tool_use",
                                    "id": tc.get("id", ""),
                                    "name": fn_name,
                                    "input": args,
                                }
                            )
                    anthropic_messages.append({"role": "assistant", "content": blocks})
                else:
                    anthropic_messages.append(
                        {"role": "assistant", "content": msg.content or ""}
                    )

            elif msg.role == "tool":
                tool_block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id or "",
                    "content": msg.content or "",
                }
                if anthropic_messages and anthropic_messages[-1]["role"] == "user":
                    prev_content = anthropic_messages[-1]["content"]
                    if isinstance(prev_content, str):
                        anthropic_messages[-1]["content"] = [
                            {"type": "text", "text": prev_content},
                            tool_block,
                        ]
                    elif isinstance(prev_content, list):
                        anthropic_messages[-1]["content"].append(tool_block)
                else:
                    anthropic_messages.append({"role": "user", "content": [tool_block]})

            elif msg.role == "user":
                user_content = msg.content or ""
                if anthropic_messages and anthropic_messages[-1]["role"] == "user":
                    prev_content = anthropic_messages[-1]["content"]
                    if isinstance(prev_content, str):
                        anthropic_messages[-1]["content"] = (
                            f"{prev_content}\n{user_content}"
                        )
                    elif isinstance(prev_content, list):
                        anthropic_messages[-1]["content"].append(
                            {"type": "text", "text": user_content}
                        )
                else:
                    anthropic_messages.append({"role": "user", "content": user_content})

            else:
                anthropic_messages.append(
                    {"role": "user", "content": msg.content or ""}
                )

        return system_text, anthropic_messages

    system_text = (
        (compiled.static_prefix if compiled else None)
        or request.system_instruction
        or default_system
    )
    user_content = (compiled.dynamic_suffix if compiled else None) or request.prompt
    return system_text, [{"role": "user", "content": user_content}]


def format_gemini_chat_contents(
    request: ProviderRequest,
    default_system: str = "",
    compiled: CompiledPrompt | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Format canonical messages into Google Gemini API format.

    Returns (system_instruction_text, contents_list).
    Gemini uses systemInstruction for system text, and contents with roles 'user', 'model', and 'function'.
    """
    if request.messages:
        sys_parts = [
            m.content
            for m in request.messages
            if m.role in ("system", "developer") and m.content
        ]
        if sys_parts:
            system_text = "\n\n".join(sys_parts)
        else:
            system_text = (
                (compiled.static_prefix if compiled else None)
                or request.system_instruction
                or default_system
            )

        gemini_contents: list[dict[str, Any]] = []
        call_id_to_name: dict[str, str] = {}

        for msg in request.messages:
            if msg.role in ("system", "developer"):
                continue

            if msg.role == "user":
                gemini_contents.append(
                    {"role": "user", "parts": [{"text": msg.content or ""}]}
                )
            elif msg.role == "assistant":
                if msg.tool_calls:
                    parts: list[dict[str, Any]] = []
                    if msg.content:
                        parts.append({"text": msg.content})
                    for tc in msg.tool_calls:
                        fn_name = tc.get("function", {}).get("name", "") or tc.get(
                            "name", ""
                        )
                        call_id = tc.get("id", "")
                        if call_id and fn_name:
                            call_id_to_name[call_id] = fn_name
                        args = tc.get("function", {}).get("arguments", {}) or tc.get(
                            "arguments", {}
                        )
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except Exception:
                                args = {}
                        parts.append(
                            {
                                "functionCall": {
                                    "name": fn_name,
                                    "args": args,
                                }
                            }
                        )
                    gemini_contents.append({"role": "model", "parts": parts})
                else:
                    gemini_contents.append(
                        {"role": "model", "parts": [{"text": msg.content or ""}]}
                    )
            elif msg.role == "tool":
                fn_name = (
                    msg.name
                    or call_id_to_name.get(msg.tool_call_id or "", "")
                    or (msg.tool_call_id or "tool")
                )
                part = {
                    "functionResponse": {
                        "name": fn_name,
                        "response": {"result": msg.content or ""},
                    }
                }
                gemini_contents.append({"role": "function", "parts": [part]})
            else:
                gemini_contents.append(
                    {"role": "user", "parts": [{"text": msg.content or ""}]}
                )

        return system_text, gemini_contents

    system_text = (
        (compiled.static_prefix if compiled else None)
        or request.system_instruction
        or default_system
    )
    user_content = (compiled.dynamic_suffix if compiled else None) or request.prompt
    return system_text, [{"parts": [{"text": user_content}]}]


class ProviderResponse(BaseModel):
    """Unified completion response returned by LLMProvider adapters.

    Fully compatible with existing UpstreamLLMResponse.
    """

    text: str
    model: str
    provider: str
    telemetry: ProviderCacheTelemetry = Field(
        ..., description="ProviderCacheTelemetry object"
    )
    finish_reason: str | None = Field(default="stop")
    raw_usage: dict[str, Any] = Field(default_factory=dict)
    tool_calls: list[dict[str, Any]] | None = Field(default=None)


class StreamChunk(BaseModel):
    """Streaming chunk emitted during SSE or token streaming."""

    delta_text: str = Field(default="", description="Incremental text token(s)")
    model: str = Field(..., description="Model generating chunk")
    provider: str = Field(..., description="Provider name")
    finish_reason: str | None = Field(default=None)
    telemetry: Any | None = Field(
        default=None, description="Usage/telemetry emitted in final chunk"
    )
    tool_call_chunks: list[dict[str, Any]] | None = Field(default=None)


@runtime_checkable
class LLMProvider(Protocol):
    """Stable internal provider interface required by Phase 01 Section 2."""

    provider_name: str

    async def complete(
        self,
        request: ProviderRequest,
        client: httpx.AsyncClient | None = None,
    ) -> ProviderResponse:
        """Execute a non-streaming completion."""
        ...

    def stream(
        self, request: ProviderRequest, client: httpx.AsyncClient | None = None
    ) -> AsyncIterator[StreamChunk]:
        """Stream completion tokens asynchronously with continuous TTFT tracking."""
        ...

    def capabilities(self, model: str) -> ModelCapabilities:
        """Return explicit capabilities for the given model under this provider."""
        ...


def _catalog_capability(
    *,
    provider: str,
    model: str,
    context_window: int,
    supports_prompt_cache: bool,
    supports_reasoning: bool = False,
    min_cache_tokens: int,
) -> ModelCapabilities:
    """Build a catalog entry with pricing sourced from the canonical pricing authority.

    R-ARCH-03: token pricing (input/output/cache-read/cache-write) is defined
    exactly once in ``app.optimizer.provider_pricing.PRICING_CATALOG``; this
    catalog contributes only the capability dimensions (context window,
    tool/stream/JSON support, prompt-cache policy, minimum cacheable prefix).
    """
    pricing = get_model_pricing(model)
    return ModelCapabilities(
        provider=provider,
        model=model,
        context_window=context_window,
        supports_streaming=True,
        supports_tools=True,
        supports_json=True,
        supports_prompt_cache=supports_prompt_cache,
        supports_embeddings=False,
        supports_reasoning=supports_reasoning,
        input_pricing=pricing.input_per_million,
        output_pricing=pricing.output_per_million,
        cache_pricing=pricing.cache_read_per_million,
        cache_write_pricing=pricing.cache_write_per_million,
        min_cache_tokens=min_cache_tokens,
    )


class ModelCapabilityCatalog:
    """Explicit catalog of known model capabilities across all supported providers."""

    _CATALOG: dict[str, ModelCapabilities] = {
        # Anthropic
        "claude-3-5-sonnet": _catalog_capability(
            provider="anthropic",
            model="claude-3-5-sonnet",
            context_window=200_000,
            supports_prompt_cache=True,
            min_cache_tokens=1024,
        ),
        "claude-3-haiku": _catalog_capability(
            provider="anthropic",
            model="claude-3-haiku",
            context_window=200_000,
            supports_prompt_cache=True,
            min_cache_tokens=1024,
        ),
        "claude-3-opus": _catalog_capability(
            provider="anthropic",
            model="claude-3-opus",
            context_window=200_000,
            supports_prompt_cache=True,
            min_cache_tokens=1024,
        ),
        # OpenAI
        "gpt-4o": _catalog_capability(
            provider="openai",
            model="gpt-4o",
            context_window=128_000,
            supports_prompt_cache=True,
            min_cache_tokens=1024,
        ),
        "gpt-4o-mini": _catalog_capability(
            provider="openai",
            model="gpt-4o-mini",
            context_window=128_000,
            supports_prompt_cache=True,
            min_cache_tokens=1024,
        ),
        "o1": _catalog_capability(
            provider="openai",
            model="o1",
            context_window=200_000,
            supports_prompt_cache=True,
            supports_reasoning=True,
            min_cache_tokens=1024,
        ),
        "o3-mini": _catalog_capability(
            provider="openai",
            model="o3-mini",
            context_window=200_000,
            supports_prompt_cache=True,
            supports_reasoning=True,
            min_cache_tokens=1024,
        ),
        # Google Gemini
        "gemini-1.5-flash": _catalog_capability(
            provider="gemini",
            model="gemini-1.5-flash",
            context_window=1_048_576,
            supports_prompt_cache=True,
            min_cache_tokens=32768,
        ),
        "gemini-1.5-pro": _catalog_capability(
            provider="gemini",
            model="gemini-1.5-pro",
            context_window=2_097_152,
            supports_prompt_cache=True,
            min_cache_tokens=32768,
        ),
        "gemini-2.0-flash": _catalog_capability(
            provider="gemini",
            model="gemini-2.0-flash",
            context_window=1_048_576,
            supports_prompt_cache=True,
            min_cache_tokens=32768,
        ),
        # Groq
        "llama-3.3-70b-versatile": _catalog_capability(
            provider="groq",
            model="llama-3.3-70b-versatile",
            context_window=128_000,
            supports_prompt_cache=False,
            min_cache_tokens=0,
        ),
        "llama-3.1-8b-instant": _catalog_capability(
            provider="groq",
            model="llama-3.1-8b-instant",
            context_window=128_000,
            supports_prompt_cache=False,
            min_cache_tokens=0,
        ),
        # DeepSeek
        "deepseek-chat": _catalog_capability(
            provider="deepseek",
            model="deepseek-chat",
            context_window=64_000,
            supports_prompt_cache=True,
            min_cache_tokens=64,
        ),
        "deepseek-reasoner": _catalog_capability(
            provider="deepseek",
            model="deepseek-reasoner",
            context_window=64_000,
            supports_prompt_cache=True,
            supports_reasoning=True,
            min_cache_tokens=64,
        ),
        # OpenRouter
        "openrouter/auto": _catalog_capability(
            provider="openrouter",
            model="openrouter/auto",
            context_window=128_000,
            supports_prompt_cache=False,
            min_cache_tokens=0,
        ),
        # Local / Self-Hosted Inference (COST-12)
        "local-model": _catalog_capability(
            provider="local",
            model="local-model",
            context_window=32_768,
            supports_prompt_cache=False,
            min_cache_tokens=0,
        ),
    }

    @classmethod
    def get(cls, model: str, provider: str | None = None) -> ModelCapabilities:
        """Resolve explicit ModelCapabilities, falling back to base pricing/policy."""
        m_lower = model.lower().strip()

        # 1. Exact match first
        if m_lower in cls._CATALOG:
            cap = cls._CATALOG[m_lower]
            if not provider or cap.provider == provider:
                return cap

        # 2. Longer keys first to prevent 'gpt-4o' masking 'gpt-4o-mini'
        for k in sorted(cls._CATALOG.keys(), key=len, reverse=True):
            if k in m_lower or m_lower in k:
                cap = cls._CATALOG[k]
                if provider and cap.provider != provider:
                    continue
                return cap

        # Fallback to pricing catalog & provider cache defaults
        pricing = get_model_pricing(model)
        prov = provider or pricing.provider
        supports_cache, min_tokens = _PROVIDER_CACHE_DEFAULTS.get(prov, (False, 1024))

        return ModelCapabilities(
            provider=prov,
            model=model,
            context_window=128_000,
            supports_streaming=True,
            supports_tools=True,
            supports_json=True,
            supports_prompt_cache=supports_cache,
            supports_embeddings=False,
            supports_reasoning="o1" in m_lower
            or "o3" in m_lower
            or "reasoner" in m_lower,
            input_pricing=pricing.input_per_million,
            output_pricing=pricing.output_per_million,
            cache_pricing=pricing.cache_read_per_million,
            cache_write_pricing=pricing.cache_write_per_million,
            min_cache_tokens=min_tokens,
        )

    @classmethod
    def list_all(cls) -> list[ModelCapabilities]:
        """Return all cataloged model capabilities."""
        return list(cls._CATALOG.values())


def get_model_capabilities(
    model: str, provider: str | None = None
) -> ModelCapabilities:
    """Helper to retrieve explicit ModelCapabilities for a model."""
    return ModelCapabilityCatalog.get(model, provider=provider)
