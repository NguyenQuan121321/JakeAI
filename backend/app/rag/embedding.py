"""API-first semantic embedding providers for JakeAI RAG pipeline.

Production uses external HTTP embedding APIs (Gemini or OpenAI) with zero local
ONNX RAM footprint. Deterministic fake vectors exist strictly for isolated tests
and are hard-blocked when ENVIRONMENT=production.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

import httpx

from app.core.config import get_settings
from app.rag.normalizer import normalize_text

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_DEFAULT_MODEL = "text-embedding-004"
_GEMINI_DEFAULT_DIM = 768
_GEMINI_BATCH_LIMIT = 100

_OPENAI_BASE_URL = "https://api.openai.com/v1"
_OPENAI_DEFAULT_MODEL = "text-embedding-3-small"
_OPENAI_DEFAULT_DIM = 1536
_OPENAI_BATCH_LIMIT = 100


class DimensionMismatchError(ValueError):
    """Raised when an embedding vector dimension does not match collection configuration."""


class EmbeddingServiceError(RuntimeError):
    """Raised when an upstream embedding API is unavailable or misconfigured."""


def _l2_normalize(vec: list[float]) -> list[float]:
    magnitude = math.sqrt(sum(x * x for x in vec))
    if magnitude <= 0.0:
        return vec
    return [x / magnitude for x in vec]


def _default_async_client(timeout_seconds: float) -> httpx.AsyncClient:
    timeout = httpx.Timeout(
        connect=min(5.0, timeout_seconds),
        read=timeout_seconds,
        write=min(10.0, timeout_seconds),
        pool=min(5.0, timeout_seconds),
    )
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


class EmbeddingProvider(ABC):
    """Abstract base contract for semantic embedding generation."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Canonical provider identifier used in Qdrant collection naming."""

    @property
    @abstractmethod
    def dimension(self) -> int:
        """Embedding vector dimension."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Name of the underlying embedding model."""

    @property
    @abstractmethod
    def version(self) -> str:
        """Version tag for index tracking."""

    def embed_text(self, text: str) -> list[float]:
        """Generate normalized embedding vector synchronously (test doubles only)."""
        _ = text
        raise RuntimeError(
            f"{type(self).__name__} is async-only; call 'await aembed_text(...)'."
        )

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Generate normalized embedding vectors synchronously (test doubles only)."""
        _ = texts
        raise RuntimeError(
            f"{type(self).__name__} is async-only; call 'await aembed_batch(...)'."
        )

    async def aembed_text(self, text: str) -> list[float]:
        """Generate normalized embedding vector for a single text asynchronously."""
        return self.embed_text(text)

    async def aembed_batch(self, texts: list[str]) -> list[list[float]]:
        """Generate normalized embedding vectors for an ordered list asynchronously."""
        return self.embed_batch(texts)


class GeminiEmbeddingProvider(EmbeddingProvider):
    """API-first embedding provider backed by the Gemini Embedding REST API."""

    def __init__(
        self,
        model_name: str | None = None,
        dimension: int | None = None,
        version: str | None = None,
        api_key: str | None = None,
        base_url: str = _GEMINI_BASE_URL,
        timeout_seconds: float | None = None,
        http_client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    ) -> None:
        settings = get_settings()
        self._model_name = (
            model_name or settings.EMBEDDING_MODEL or _GEMINI_DEFAULT_MODEL
        )
        self._dimension = int(
            dimension or settings.EMBEDDING_DIMENSION or _GEMINI_DEFAULT_DIM
        )
        self._version = version or settings.EMBEDDING_VERSION
        self._api_key = api_key if api_key is not None else settings.GEMINI_API_KEY
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else getattr(settings, "EMBEDDING_TIMEOUT_SECONDS", 15.0)
        )
        self._http_client_factory = http_client_factory or _default_async_client

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def version(self) -> str:
        return self._version

    def _require_api_key(self) -> str:
        if not self._api_key or not self._api_key.strip():
            raise EmbeddingServiceError(
                "GEMINI_API_KEY is required for Gemini embeddings."
            )
        return self._api_key.strip()

    def _validate_vector(self, raw_values: Any, index: int) -> list[float]:
        if not isinstance(raw_values, list) or not raw_values:
            raise EmbeddingServiceError(
                f"Gemini embedding response missing vector values at index {index}."
            )
        vec = [float(x) for x in raw_values]
        if len(vec) != self._dimension:
            raise DimensionMismatchError(
                f"Generated embedding dimension {len(vec)} does not match "
                f"configured dimension {self._dimension} for text at index {index}"
            )
        return _l2_normalize(vec)

    async def aembed_text(self, text: str) -> list[float]:
        api_key = self._require_api_key()
        cleaned = normalize_text(text) if text else ""
        url = f"{self._base_url}/models/{self._model_name}:embedContent"
        payload: dict[str, Any] = {
            "model": f"models/{self._model_name}",
            "content": {"parts": [{"text": cleaned}]},
            "outputDimensionality": self._dimension,
        }
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        try:
            async with self._http_client_factory(self._timeout_seconds) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise EmbeddingServiceError(
                f"Gemini embedding request failed ({type(exc).__name__})."
            ) from None

        if resp.status_code != 200:
            raise EmbeddingServiceError(
                f"Gemini embedding API returned HTTP {resp.status_code}."
            )

        try:
            body = resp.json()
        except ValueError:
            raise EmbeddingServiceError(
                "Gemini embedding API returned invalid JSON."
            ) from None

        embedding_obj = body.get("embedding") if isinstance(body, dict) else None
        raw_values = (
            embedding_obj.get("values") if isinstance(embedding_obj, dict) else None
        )
        return self._validate_vector(raw_values, index=0)

    async def aembed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        api_key = self._require_api_key()
        url = f"{self._base_url}/models/{self._model_name}:batchEmbedContents"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        results: list[list[float]] = []

        async with self._http_client_factory(self._timeout_seconds) as client:
            for offset in range(0, len(texts), _GEMINI_BATCH_LIMIT):
                chunk = texts[offset : offset + _GEMINI_BATCH_LIMIT]
                requests_payload = [
                    {
                        "model": f"models/{self._model_name}",
                        "content": {
                            "parts": [{"text": normalize_text(t) if t else ""}]
                        },
                        "outputDimensionality": self._dimension,
                    }
                    for t in chunk
                ]
                try:
                    resp = await client.post(
                        url,
                        json={"requests": requests_payload},
                        headers=headers,
                    )
                except httpx.HTTPError as exc:
                    raise EmbeddingServiceError(
                        f"Gemini batch embedding request failed ({type(exc).__name__})."
                    ) from None

                if resp.status_code != 200:
                    raise EmbeddingServiceError(
                        f"Gemini batch embedding API returned HTTP {resp.status_code}."
                    )

                try:
                    body = resp.json()
                except ValueError:
                    raise EmbeddingServiceError(
                        "Gemini batch embedding API returned invalid JSON."
                    ) from None

                embeddings = body.get("embeddings") if isinstance(body, dict) else None
                if not isinstance(embeddings, list) or len(embeddings) != len(chunk):
                    raise EmbeddingServiceError(
                        "Gemini batch embedding response count mismatch."
                    )

                for i, emb_obj in enumerate(embeddings):
                    raw_values = (
                        emb_obj.get("values") if isinstance(emb_obj, dict) else None
                    )
                    results.append(self._validate_vector(raw_values, index=offset + i))

        return results


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """API-first embedding provider backed by the OpenAI Embeddings REST API."""

    def __init__(
        self,
        model_name: str | None = None,
        dimension: int | None = None,
        version: str | None = None,
        api_key: str | None = None,
        base_url: str = _OPENAI_BASE_URL,
        timeout_seconds: float | None = None,
        http_client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    ) -> None:
        settings = get_settings()
        self._model_name = model_name or _OPENAI_DEFAULT_MODEL
        self._dimension = int(dimension or _OPENAI_DEFAULT_DIM)
        self._version = version or settings.EMBEDDING_VERSION
        self._api_key = api_key if api_key is not None else settings.OPENAI_API_KEY
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else getattr(settings, "EMBEDDING_TIMEOUT_SECONDS", 15.0)
        )
        self._http_client_factory = http_client_factory or _default_async_client

    @property
    def provider_name(self) -> str:
        return "openai"

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def version(self) -> str:
        return self._version

    def _require_api_key(self) -> str:
        if not self._api_key or not self._api_key.strip():
            raise EmbeddingServiceError(
                "OPENAI_API_KEY is required for OpenAI embeddings."
            )
        return self._api_key.strip()

    async def aembed_text(self, text: str) -> list[float]:
        results = await self.aembed_batch([text])
        if not results:
            raise EmbeddingServiceError(
                "OpenAI embedding API returned an empty result."
            )
        return results[0]

    async def aembed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        api_key = self._require_api_key()
        url = f"{self._base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        results: list[list[float]] = []

        async with self._http_client_factory(self._timeout_seconds) as client:
            for offset in range(0, len(texts), _OPENAI_BATCH_LIMIT):
                chunk = texts[offset : offset + _OPENAI_BATCH_LIMIT]
                cleaned = [normalize_text(t) if t else "" for t in chunk]
                payload: dict[str, Any] = {
                    "model": self._model_name,
                    "input": cleaned,
                    "dimensions": self._dimension,
                }
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                except httpx.HTTPError as exc:
                    raise EmbeddingServiceError(
                        f"OpenAI embedding request failed ({type(exc).__name__})."
                    ) from None

                if resp.status_code != 200:
                    raise EmbeddingServiceError(
                        f"OpenAI embedding API returned HTTP {resp.status_code}."
                    )

                try:
                    body = resp.json()
                except ValueError:
                    raise EmbeddingServiceError(
                        "OpenAI embedding API returned invalid JSON."
                    ) from None

                data_items = body.get("data") if isinstance(body, dict) else None
                if not isinstance(data_items, list) or len(data_items) != len(chunk):
                    raise EmbeddingServiceError(
                        "OpenAI embedding response count mismatch."
                    )

                # Sort by response index to guarantee exact input ordering.
                ordered_items = sorted(
                    data_items,
                    key=lambda item: (
                        int(item.get("index", 0)) if isinstance(item, dict) else 0
                    ),
                )
                for i, item in enumerate(ordered_items):
                    raw_values = (
                        item.get("embedding") if isinstance(item, dict) else None
                    )
                    if not isinstance(raw_values, list) or not raw_values:
                        raise EmbeddingServiceError(
                            f"OpenAI embedding response missing vector at index {offset + i}."
                        )
                    vec = [float(x) for x in raw_values]
                    if len(vec) != self._dimension:
                        raise DimensionMismatchError(
                            f"Generated embedding dimension {len(vec)} does not match "
                            f"configured dimension {self._dimension} for text at index {offset + i}"
                        )
                    results.append(_l2_normalize(vec))

        return results


class TestOnlyFakeEmbeddingProvider(EmbeddingProvider):
    """Deterministic pseudo-vector generator strictly guarded for test environments."""

    __test__ = False

    def __init__(
        self,
        dimension: int | None = None,
        model_name: str = "test-fake-embedding",
        version: str = "test-v1.0",
    ) -> None:
        settings = get_settings()
        env = os.environ.get("ENVIRONMENT", settings.ENVIRONMENT).lower()
        if env == "production":
            raise RuntimeError(
                "CRITICAL SECURITY / GROUNDING INVARIANT: "
                "TestOnlyFakeEmbeddingProvider is strictly prohibited in production environments."
            )
        self._dimension = int(dimension or settings.EMBEDDING_DIMENSION or 768)
        self._model_name = model_name
        self._version = version

    @property
    def provider_name(self) -> str:
        return "test_fake"

    @property
    def dimension(self) -> int:
        return self._dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def version(self) -> str:
        return self._version

    def _generate_vector(self, text: str) -> list[float]:
        norm = normalize_text(text)
        seed_bytes = hashlib.sha256(norm.encode("utf-8")).digest()

        vec: list[float] = []
        for i in range(self._dimension):
            byte_val = seed_bytes[i % len(seed_bytes)]
            val = (byte_val / 127.5) - 1.0 + (i * 0.001)
            vec.append(val)

        return _l2_normalize(vec)

    def embed_text(self, text: str) -> list[float]:
        return self._generate_vector(text)

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self._generate_vector(t) for t in texts]

    async def aembed_text(self, text: str) -> list[float]:
        return self._generate_vector(text)

    async def aembed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self._generate_vector(t) for t in texts]


_GLOBAL_EMBEDDING_PROVIDER: EmbeddingProvider | None = None


def get_embedding_provider(provider_type: str | None = None) -> EmbeddingProvider:
    """Factory retrieving the configured singleton EmbeddingProvider."""
    global _GLOBAL_EMBEDDING_PROVIDER
    if _GLOBAL_EMBEDDING_PROVIDER is not None and provider_type is None:
        return _GLOBAL_EMBEDDING_PROVIDER

    settings = get_settings()
    ptype = (provider_type or settings.EMBEDDING_PROVIDER).strip().lower()
    provider: EmbeddingProvider

    if ptype == "test_fake":
        provider = TestOnlyFakeEmbeddingProvider(
            dimension=settings.EMBEDDING_DIMENSION,
            model_name="test-fake-embedding",
            version=settings.EMBEDDING_VERSION,
        )
    elif ptype == "gemini":
        provider = GeminiEmbeddingProvider(
            model_name=(
                settings.EMBEDDING_MODEL
                if settings.EMBEDDING_PROVIDER.lower() == "gemini"
                else _GEMINI_DEFAULT_MODEL
            ),
            dimension=(
                settings.EMBEDDING_DIMENSION
                if settings.EMBEDDING_PROVIDER.lower() == "gemini"
                else _GEMINI_DEFAULT_DIM
            ),
            version=settings.EMBEDDING_VERSION,
        )
    elif ptype == "openai":
        use_settings = settings.EMBEDDING_PROVIDER.lower() == "openai"
        provider = OpenAIEmbeddingProvider(
            model_name=(
                settings.EMBEDDING_MODEL
                if use_settings and settings.EMBEDDING_MODEL != _GEMINI_DEFAULT_MODEL
                else _OPENAI_DEFAULT_MODEL
            ),
            dimension=(
                settings.EMBEDDING_DIMENSION
                if use_settings and settings.EMBEDDING_DIMENSION != _GEMINI_DEFAULT_DIM
                else _OPENAI_DEFAULT_DIM
            ),
            version=settings.EMBEDDING_VERSION,
        )
    else:
        raise ValueError(
            f"Unsupported EMBEDDING_PROVIDER '{ptype}'. Allowed: gemini, openai, test_fake."
        )

    if provider_type is None:
        _GLOBAL_EMBEDDING_PROVIDER = provider

    return provider


def set_embedding_provider(provider: EmbeddingProvider | None) -> None:
    """Set or reset the global embedding provider instance (useful in tests)."""
    global _GLOBAL_EMBEDDING_PROVIDER
    _GLOBAL_EMBEDDING_PROVIDER = provider
