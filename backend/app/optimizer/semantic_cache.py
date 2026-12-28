"""Slim opt-in Tier-1 exact match cache backed by Redis.

Replaces the removed Tier-2 Qdrant semantic vector cache.
- Opt-in via EXACT_CACHE_ENABLED (default False).
- Strict tenant_id + provider + model + canonical prompt/messages/tools/params hash.
- Short configurable TTL (EXACT_CACHE_TTL_SECONDS, default 300s).
- Bounded in-memory fallback dict (max 1,000 entries) only when Redis is unreachable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from typing import Any

from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.redis_client import (
    acquire_redis_client,
    is_client_bound_to_current_loop,
    is_mock_redis_client,
)

logger = logging.getLogger(__name__)

CACHE_VERSION = "v2.1"
_MAX_MEMORY_ENTRIES = 1000


class CacheMetrics(BaseModel):
    """Telemetry counters for exact cache lookups."""

    total_requests: int = 0
    exact_hits: int = 0
    semantic_hits: int = 0
    misses: int = 0
    tokens_avoided: int = 0
    cost_avoided_usd: float = 0.0

    @property
    def total_hits(self) -> int:
        return self.exact_hits + self.semantic_hits

    @property
    def hit_rate_pct(self) -> float:
        if self.total_requests == 0:
            return 0.0
        return round((self.total_hits / self.total_requests) * 100.0, 2)


class SemanticCacheEntry(BaseModel):
    """Cached exact-match response item."""

    prompt: str
    response: str
    tenant_id: str
    model: str = "default"
    provider: str = "generic"
    parameters: dict[str, Any] = Field(default_factory=dict)
    version: str = CACHE_VERSION
    citations: list[dict[str, Any]] = Field(default_factory=list)
    mascot_state: str = "idle"
    similarity_score: float = 1.0
    cache_type: str = "exact"
    cached_at: float = Field(default_factory=time.time)
    ttl_seconds: int = 300
    tokens_avoided: int = 0
    cost_avoided_usd: float = 0.0
    system_instructions: str = ""
    tools: list[dict[str, Any]] | None = None
    response_format: dict[str, Any] | str | None = None


def _normalize_system_text(text: str) -> str:
    nfc_text = unicodedata.normalize("NFC", text.strip())
    return re.sub(r"[ \t]+", " ", nfc_text)


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _compute_hash(
    text: str,
    tenant_id: str,
    model: str = "default",
    provider: str = "generic",
    version: str = CACHE_VERSION,
) -> str:
    nfc_text = unicodedata.normalize("NFC", text.strip().lower())
    normalized = re.sub(r"\s+", " ", nfc_text)
    payload = f"{tenant_id}:{provider}:{model}:{version}:{normalized}".encode()
    return hashlib.sha256(payload).hexdigest()


def _canonical_messages_repr(
    messages: list[dict[str, Any]] | list[Any] | None,
) -> str:
    if not messages:
        return ""
    parts: list[str] = []
    for msg in messages:
        if isinstance(msg, dict):
            role = str(msg.get("role") or "").strip().lower()
            raw_content = msg.get("content")
            name = msg.get("name")
            tool_call_id = msg.get("tool_call_id")
            tool_calls = msg.get("tool_calls")
        else:
            role = str(getattr(msg, "role", "") or "").strip().lower()
            raw_content = getattr(msg, "content", None)
            name = getattr(msg, "name", None)
            tool_call_id = getattr(msg, "tool_call_id", None)
            tool_calls = getattr(msg, "tool_calls", None)

        content_str = (
            _normalize_text(str(raw_content)) if raw_content is not None else ""
        )
        name_str = f":name={name}" if name else ""
        tcid_str = f":tcid={tool_call_id}" if tool_call_id else ""
        tc_str = (
            f":tc={json.dumps(tool_calls, sort_keys=True, separators=(',', ':'))}"
            if tool_calls
            else ""
        )
        parts.append(f"{role}:{content_str}{name_str}{tcid_str}{tc_str}")
    return "\x1e".join(parts)


def _canonical_tools_repr(tools: list[dict[str, Any]] | None) -> str:
    if not tools:
        return ""
    return json.dumps(tools, sort_keys=True, separators=(",", ":"))


def _canonical_response_format_repr(
    response_format: dict[str, Any] | str | None,
) -> str:
    if not response_format:
        return ""
    if isinstance(response_format, str):
        return response_format.strip().lower()
    return json.dumps(response_format, sort_keys=True, separators=(",", ":"))


def _canonical_params_repr(params: dict[str, Any] | None) -> str:
    if not params:
        return ""
    filtered = {k: v for k, v in sorted(params.items()) if v is not None}
    if not filtered:
        return ""
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"))


def compute_context_hash(
    rag_context: str | None = None,
    dynamic_context: str | None = None,
) -> str:
    if not rag_context and not dynamic_context:
        return ""
    combined = "\x1f".join(
        [
            _normalize_system_text(rag_context or ""),
            _normalize_system_text(dynamic_context or ""),
        ]
    )
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


def compute_cache_identity(
    *,
    tenant_id: str,
    provider: str = "generic",
    model: str = "default",
    system_instructions: str = "",
    messages: list[dict[str, Any]] | list[Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    response_format: dict[str, Any] | str | None = None,
    generation_params: dict[str, Any] | None = None,
    rag_context: str = "",
    dynamic_context: str = "",
    version: str = CACHE_VERSION,
) -> str:
    """Compute canonical SHA-256 cache identity across all generation-relevant fields."""
    payload = "\x1f".join(
        [
            f"v={version}",
            f"t={tenant_id}",
            f"p={provider.strip().lower()}",
            f"m={model.strip().lower()}",
            f"si={_normalize_system_text(system_instructions) if system_instructions else ''}",
            f"msgs={_canonical_messages_repr(messages)}",
            f"tools={_canonical_tools_repr(tools)}",
            f"rf={_canonical_response_format_repr(response_format)}",
            f"params={_canonical_params_repr(generation_params)}",
            f"rag={_normalize_system_text(rag_context) if rag_context else ''}",
            f"dyn={_normalize_system_text(dynamic_context) if dynamic_context else ''}",
        ]
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class ExactCacheManager:
    """Opt-in Tier-1 exact match cache backed by Redis with bounded memory fallback."""

    def __init__(
        self,
        redis_client: Any | None = None,
        default_ttl: int | None = None,
        *,
        enabled: bool | None = None,
    ) -> None:
        settings = get_settings()
        self.redis_client = redis_client
        self._explicit_enabled = enabled
        self.default_ttl = (
            default_ttl
            if default_ttl is not None
            else int(getattr(settings, "EXACT_CACHE_TTL_SECONDS", 300))
        )
        self._memory_exact: OrderedDict[str, SemanticCacheEntry] = OrderedDict()
        self._redis_available: bool = True
        self._redis_retry_after: float = 0.0
        self.metrics = CacheMetrics()

    @property
    def enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        return bool(getattr(get_settings(), "EXACT_CACHE_ENABLED", False))

    def get_metrics(self) -> dict[str, Any]:
        return {
            "total_requests": self.metrics.total_requests,
            "exact_hits": self.metrics.exact_hits,
            "semantic_hits": 0,
            "total_hits": self.metrics.exact_hits,
            "misses": self.metrics.misses,
            "hit_rate_pct": self.metrics.hit_rate_pct,
            "tokens_avoided": self.metrics.tokens_avoided,
            "cost_avoided_usd": round(self.metrics.cost_avoided_usd, 6),
        }

    def reset_metrics(self) -> None:
        self.metrics = CacheMetrics()

    async def _get_redis(self) -> Any | None:
        if self.redis_client is not None:
            if is_mock_redis_client(self.redis_client):
                return self.redis_client
            if not is_client_bound_to_current_loop(self.redis_client):
                self.redis_client = None
            else:
                return self.redis_client
        now = time.time()
        if not self._redis_available and now < self._redis_retry_after:
            return None
        settings = get_settings()
        client = await acquire_redis_client(
            connect_timeout=settings.REDIS_CONNECT_TIMEOUT_SECONDS,
            socket_timeout=settings.REDIS_CONNECT_TIMEOUT_SECONDS,
        )
        if client is None:
            self._redis_available = False
            self._redis_retry_after = time.time() + settings.REDIS_COOLDOWN_SECONDS
            self.redis_client = None
            return None
        self.redis_client = client
        self._redis_available = True
        self._redis_retry_after = 0.0
        return client

    @staticmethod
    def _normalize_inputs(
        prompt: str,
        parameters: dict[str, Any] | None,
        system_instructions: str,
        messages: list[dict[str, Any]] | None,
        tools: list[dict[str, Any]] | None,
        response_format: dict[str, Any] | str | None,
        generation_params: dict[str, Any] | None,
    ) -> tuple[
        list[dict[str, Any]],
        str,
        list[dict[str, Any]] | None,
        dict[str, Any] | str | None,
        dict[str, Any],
    ]:
        effective_messages = list(messages) if messages is not None else []
        if not effective_messages:
            effective_messages = [{"role": "user", "content": prompt}]
        elif prompt and not any(
            (m.get("content") if isinstance(m, dict) else getattr(m, "content", ""))
            == prompt
            for m in effective_messages
        ):
            effective_messages.append({"role": "user", "content": prompt})

        combined_params = dict(generation_params or parameters or {})
        effective_tools = (
            tools if tools is not None else combined_params.pop("tools", None)
        )
        effective_rf = (
            response_format
            if response_format is not None
            else combined_params.pop("response_format", None)
        )
        effective_system = (
            system_instructions
            if system_instructions
            else combined_params.pop("system_instructions", "")
        )
        return (
            effective_messages,
            effective_system,
            effective_tools,
            effective_rf,
            combined_params,
        )

    async def get(
        self,
        prompt: str,
        tenant_id: str,
        model: str = "default",
        provider: str = "generic",
        parameters: dict[str, Any] | None = None,
        version: str = CACHE_VERSION,
        *,
        system_instructions: str = "",
        messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | str | None = None,
        generation_params: dict[str, Any] | None = None,
        rag_context: str | None = None,
        dynamic_context: str | None = None,
        exact_only: bool = True,
    ) -> SemanticCacheEntry | None:
        """Look up an exact-match cached response when EXACT_CACHE_ENABLED is true."""
        _ = exact_only
        if not self.enabled:
            return None

        from app.core.identity_state import authorize_bound_effect, principal_namespace

        await authorize_bound_effect(tenant_id)
        tenant_id = principal_namespace(tenant_id)
        self.metrics.total_requests += 1

        (
            effective_messages,
            effective_system,
            effective_tools,
            effective_rf,
            combined_params,
        ) = self._normalize_inputs(
            prompt,
            parameters,
            system_instructions,
            messages,
            tools,
            response_format,
            generation_params,
        )

        exact_key = compute_cache_identity(
            tenant_id=tenant_id,
            provider=provider,
            model=model,
            system_instructions=effective_system,
            messages=effective_messages,
            tools=effective_tools,
            response_format=effective_rf,
            generation_params=combined_params if combined_params else None,
            rag_context=rag_context or "",
            dynamic_context=dynamic_context or "",
            version=version,
        )

        redis_conn = await self._get_redis()
        if redis_conn is not None:
            try:
                raw_data = await redis_conn.get(f"cache:exact:{tenant_id}:{exact_key}")
                if raw_data:
                    entry = SemanticCacheEntry(**json.loads(raw_data))
                    entry.cache_type = "exact"
                    entry.similarity_score = 1.0
                    self.metrics.exact_hits += 1
                    self.metrics.tokens_avoided += entry.tokens_avoided
                    self.metrics.cost_avoided_usd += entry.cost_avoided_usd
                    return entry
            except Exception:
                settings = get_settings()
                self._redis_available = False
                self._redis_retry_after = time.time() + settings.REDIS_COOLDOWN_SECONDS
                self.redis_client = None

        mem_key = f"{tenant_id}:{exact_key}"
        entry_mem = self._memory_exact.get(mem_key)
        if entry_mem is not None:
            if (time.time() - entry_mem.cached_at) <= entry_mem.ttl_seconds:
                self._memory_exact.move_to_end(mem_key)
                entry_mem.cache_type = "exact"
                entry_mem.similarity_score = 1.0
                self.metrics.exact_hits += 1
                self.metrics.tokens_avoided += entry_mem.tokens_avoided
                self.metrics.cost_avoided_usd += entry_mem.cost_avoided_usd
                return entry_mem
            self._memory_exact.pop(mem_key, None)

        self.metrics.misses += 1
        return None

    async def set(
        self,
        prompt: str,
        tenant_id: str,
        response: str,
        model: str = "default",
        provider: str = "generic",
        parameters: dict[str, Any] | None = None,
        version: str = CACHE_VERSION,
        citations: list[dict[str, Any]] | None = None,
        mascot_state: str = "idle",
        ttl_seconds: int | None = None,
        tokens_avoided: int = 0,
        cost_avoided_usd: float = 0.0,
        *,
        system_instructions: str = "",
        messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | str | None = None,
        generation_params: dict[str, Any] | None = None,
        rag_context: str | None = None,
        dynamic_context: str | None = None,
    ) -> SemanticCacheEntry | None:
        """Store an exact-match response when EXACT_CACHE_ENABLED is true."""
        if not self.enabled:
            return None

        from app.core.identity_state import authorize_bound_effect, principal_namespace

        await authorize_bound_effect(tenant_id)
        tenant_id = principal_namespace(tenant_id)

        (
            effective_messages,
            effective_system,
            effective_tools,
            effective_rf,
            combined_params,
        ) = self._normalize_inputs(
            prompt,
            parameters,
            system_instructions,
            messages,
            tools,
            response_format,
            generation_params,
        )
        exact_key = compute_cache_identity(
            tenant_id=tenant_id,
            provider=provider,
            model=model,
            system_instructions=effective_system,
            messages=effective_messages,
            tools=effective_tools,
            response_format=effective_rf,
            generation_params=combined_params if combined_params else None,
            rag_context=rag_context or "",
            dynamic_context=dynamic_context or "",
            version=version,
        )
        ttl = max(1, int(ttl_seconds if ttl_seconds is not None else self.default_ttl))
        entry = SemanticCacheEntry(
            prompt=prompt,
            response=response,
            tenant_id=tenant_id,
            model=model,
            provider=provider,
            parameters=combined_params,
            version=version,
            citations=citations or [],
            mascot_state=mascot_state,
            similarity_score=1.0,
            cache_type="exact",
            cached_at=time.time(),
            ttl_seconds=ttl,
            tokens_avoided=tokens_avoided,
            cost_avoided_usd=cost_avoided_usd,
            system_instructions=effective_system,
            tools=effective_tools,
            response_format=effective_rf,
        )

        redis_conn = await self._get_redis()
        if redis_conn is not None:
            try:
                await redis_conn.set(
                    f"cache:exact:{tenant_id}:{exact_key}",
                    entry.model_dump_json(),
                    ex=ttl,
                )
            except Exception:
                settings = get_settings()
                self._redis_available = False
                self._redis_retry_after = time.time() + settings.REDIS_COOLDOWN_SECONDS
                self.redis_client = None

        mem_key = f"{tenant_id}:{exact_key}"
        self._memory_exact[mem_key] = entry
        self._memory_exact.move_to_end(mem_key)
        while len(self._memory_exact) > _MAX_MEMORY_ENTRIES:
            self._memory_exact.popitem(last=False)
        return entry

    async def invalidate(self, tenant_id: str | None = None) -> int:
        """Delete cached entries for a tenant (or all entries if tenant_id is None)."""
        deleted = 0
        if tenant_id is None:
            deleted += len(self._memory_exact)
            self._memory_exact.clear()
            pattern = "cache:exact:*"
        else:
            from app.core.identity_state import principal_namespace

            ns = principal_namespace(tenant_id)
            prefix = f"{ns}:"
            to_remove = [k for k in self._memory_exact if k.startswith(prefix)]
            for k in to_remove:
                self._memory_exact.pop(k, None)
                deleted += 1
            pattern = f"cache:exact:{ns}:*"

        redis_conn = await self._get_redis()
        if redis_conn is not None:
            try:
                keys = [k async for k in redis_conn.scan_iter(match=pattern)]
                if keys:
                    deleted += int(await redis_conn.delete(*keys))
            except Exception:
                logger.debug("Exact cache Redis invalidation skipped")
        return deleted


# Backward-compatible aliases until Phase J3 removes remaining callers.
SemanticCacheManager = ExactCacheManager

_exact_cache_manager: ExactCacheManager | None = None


def get_exact_cache_manager() -> ExactCacheManager:
    global _exact_cache_manager
    if _exact_cache_manager is None:
        _exact_cache_manager = ExactCacheManager()
    return _exact_cache_manager


def get_semantic_cache_manager() -> ExactCacheManager:
    return get_exact_cache_manager()
