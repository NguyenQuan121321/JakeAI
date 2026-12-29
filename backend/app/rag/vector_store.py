"""Qdrant dense vector store with dimension-safe collections and payload indexes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from typing import Any

from app.core.config import get_settings
from app.core.redis_client import (
    is_client_bound_to_current_loop,
    is_mock_redis_client,
)
from app.rag.embedding import (
    DimensionMismatchError,
    EmbeddingProvider,
    get_embedding_provider,
)
from app.rag.models import DocumentChunk

logger = logging.getLogger(__name__)


class VectorStoreUnavailableError(RuntimeError):
    """Raised when Qdrant is unreachable and memory fallback is disallowed."""


def build_collection_name(provider_name: str, dimension: int) -> str:
    """Build dimension-safe collection name: jakeai_docs_<provider>_<dim>."""
    safe_provider = re.sub(r"[^a-z0-9_]+", "_", provider_name.strip().lower()).strip(
        "_"
    )
    if not safe_provider:
        safe_provider = "default"
    return f"jakeai_docs_{safe_provider}_{int(dimension)}"


def derive_point_id(chunk: DocumentChunk) -> str:
    """Generate deterministic UUIDv5 point ID for idempotent Qdrant upserts."""
    doc_id = str(chunk.metadata.get("document_id") or chunk.source)
    chunk_index = chunk.metadata.get("chunk_index")
    suffix = str(chunk_index) if chunk_index is not None else chunk.chunk_id
    key = f"{chunk.tenant_id}:{doc_id}:{suffix}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _cosine_similarity(v1: list[float], v2: list[float]) -> float:
    """Compute cosine similarity between two normalized vectors."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2, strict=False))
    return max(0.0, min(1.0, dot))


class QdrantVectorStore:
    """Qdrant dense vector store with strict tenant isolation and payload indexes."""

    def __init__(
        self,
        collection_name: str | None = None,
        dimension: int | None = None,
        url: str | None = None,
        api_key: str | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        allow_memory_fallback: bool | None = None,
    ) -> None:
        self.embedding_provider = embedding_provider or get_embedding_provider()
        if dimension is not None and dimension != self.embedding_provider.dimension:
            raise DimensionMismatchError(
                f"Specified dimension {dimension} does not match embedding provider "
                f"dimension {self.embedding_provider.dimension}"
            )
        self.dimension = dimension or self.embedding_provider.dimension
        self.collection_name = collection_name or build_collection_name(
            self.embedding_provider.provider_name, self.dimension
        )

        settings = get_settings()
        self.url = url or settings.QDRANT_URL
        self.api_key: str | None = (
            api_key if api_key is not None else (settings.QDRANT_API_KEY or None)
        )

        # Never mirror vectors into RAM in production or for live embedding providers
        # unless a test explicitly opts into the isolated in-memory test double.
        if settings.ENVIRONMENT.lower() == "production":
            self._allow_memory_fallback = False
        elif allow_memory_fallback is not None:
            self._allow_memory_fallback = allow_memory_fallback
        else:
            self._allow_memory_fallback = (
                self.embedding_provider.provider_name == "test_fake"
            )

        # Isolated test-only double: tenant_id -> point_id -> (DocumentChunk, embedding)
        self._memory_vectors: dict[
            str, dict[str, tuple[DocumentChunk, list[float]]]
        ] = {}
        self._client: Any = None
        self._is_qdrant_available = False
        self._indexes_ensured = False
        self._qdrant_retry_after: float = 0.0
        self._qdrant_cooldown_seconds: float = 30.0

    async def _ensure_payload_indexes(self, client: Any) -> None:
        """Create mandatory KEYWORD payload indexes on tenant_id and document_id."""
        if self._indexes_ensured:
            return
        from qdrant_client.http import models

        for field_name in ("tenant_id", "document_id"):
            await client.create_payload_index(
                collection_name=self.collection_name,
                field_name=field_name,
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
        self._indexes_ensured = True

    def _mark_unavailable(self) -> None:
        self._client = None
        self._is_qdrant_available = False
        self._indexes_ensured = False
        self._qdrant_retry_after = time.monotonic() + self._qdrant_cooldown_seconds

    async def _get_client(self) -> Any:
        """Lazily initialize Qdrant client, collection, and payload indexes."""
        if self._client is not None and self._is_qdrant_available:
            if is_mock_redis_client(self._client) or is_client_bound_to_current_loop(
                self._client
            ):
                return self._client
            self._client = None
            self._indexes_ensured = False

        now = time.monotonic()
        if not self._is_qdrant_available and now < self._qdrant_retry_after:
            return None

        try:
            from qdrant_client import AsyncQdrantClient
            from qdrant_client.http import models

            timeout = 1 if self._allow_memory_fallback else 5
            client = AsyncQdrantClient(
                url=self.url,
                api_key=self.api_key or None,
                timeout=timeout,
                check_compatibility=False,
            )
            if await client.collection_exists(self.collection_name):
                col_info = await client.get_collection(self.collection_name)
                existing_dim = getattr(
                    getattr(col_info.config.params, "vectors", None), "size", None
                )
                if existing_dim is not None and existing_dim != self.dimension:
                    raise DimensionMismatchError(
                        f"Qdrant collection '{self.collection_name}' has dimension {existing_dim}, "
                        f"which does not match embedding provider dimension {self.dimension}"
                    )
            else:
                await client.create_collection(
                    collection_name=self.collection_name,
                    vectors_config=models.VectorParams(
                        size=self.dimension,
                        distance=models.Distance.COSINE,
                    ),
                )
            self._indexes_ensured = False
            await self._ensure_payload_indexes(client)
            with contextlib.suppress(Exception):
                client._jakeai_bound_loop = asyncio.get_running_loop()  # type: ignore[attr-defined]
            self._client = client
            self._is_qdrant_available = True
            self._qdrant_retry_after = 0.0
        except DimensionMismatchError:
            raise
        except Exception as exc:
            logger.debug("Qdrant unavailable (%s)", exc)
            self._mark_unavailable()
        return self._client

    async def check_health(self) -> bool:
        """Probe live Qdrant connectivity without falling back to memory."""
        client = await self._get_client()
        if client is None or not self._is_qdrant_available:
            return False
        try:
            await client.collection_exists(self.collection_name)
            return True
        except Exception:
            self._mark_unavailable()
            return False

    async def upsert(self, chunks: list[DocumentChunk]) -> None:
        """Embed and upsert document chunks into Qdrant with strict tenant payload."""
        if not chunks:
            return

        texts = [c.content for c in chunks]
        embeddings = await self.embedding_provider.aembed_batch(texts)

        for emb in embeddings:
            if len(emb) != self.dimension:
                raise DimensionMismatchError(
                    f"Generated embedding dimension {len(emb)} does not match "
                    f"vector store dimension {self.dimension}"
                )

        for chunk in chunks:
            chunk.metadata["embedding_model"] = self.embedding_provider.model_name
            chunk.metadata["embedding_dimension"] = self.embedding_provider.dimension
            chunk.metadata["embedding_version"] = self.embedding_provider.version

        client = await self._get_client()
        if client is not None and self._is_qdrant_available:
            try:
                from qdrant_client.http import models

                points = []
                for chunk, emb in zip(chunks, embeddings, strict=True):
                    point_id = derive_point_id(chunk)
                    doc_id = str(chunk.metadata.get("document_id") or chunk.source)
                    chunk_index = int(chunk.metadata.get("chunk_index", 0) or 0)
                    points.append(
                        models.PointStruct(
                            id=point_id,
                            vector=emb,
                            payload={
                                "tenant_id": chunk.tenant_id,
                                "document_id": doc_id,
                                "source": chunk.source,
                                "chunk_index": chunk_index,
                                "content": chunk.content,
                                "chunk_id": chunk.chunk_id,
                                "metadata": chunk.metadata,
                            },
                        )
                    )
                await client.upsert(
                    collection_name=self.collection_name,
                    points=points,
                    wait=True,
                )
                return
            except Exception as exc:
                logger.warning("Failed to upsert to Qdrant (%s)", exc)
                self._mark_unavailable()
                if not self._allow_memory_fallback:
                    raise VectorStoreUnavailableError(
                        "Qdrant vector store is unavailable during upsert."
                    ) from None
        elif not self._allow_memory_fallback:
            raise VectorStoreUnavailableError(
                "Qdrant vector store is unavailable during upsert."
            )

        # Isolated test-only double (never active in production or live providers).
        for chunk, emb in zip(chunks, embeddings, strict=True):
            tenant = chunk.tenant_id
            if tenant not in self._memory_vectors:
                self._memory_vectors[tenant] = {}
            point_id = derive_point_id(chunk)
            self._memory_vectors[tenant][point_id] = (chunk, emb)

    async def search(
        self,
        query: str,
        tenant_id: str,
        top_k: int = 5,
    ) -> list[DocumentChunk]:
        """Query dense embeddings with strict tenant_id filter and post-filter."""
        query_emb = await self.embedding_provider.aembed_text(query)

        if len(query_emb) != self.dimension:
            raise DimensionMismatchError(
                f"Query embedding dimension {len(query_emb)} does not match "
                f"vector store dimension {self.dimension}"
            )

        client = await self._get_client()
        if client is not None and self._is_qdrant_available:
            try:
                from qdrant_client.http import models

                tenant_filter = models.Filter(
                    must=[
                        models.FieldCondition(
                            key="tenant_id",
                            match=models.MatchValue(value=tenant_id),
                        )
                    ]
                )
                if hasattr(client, "query_points"):
                    query_res = await client.query_points(
                        collection_name=self.collection_name,
                        query=query_emb,
                        query_filter=tenant_filter,
                        limit=top_k,
                    )
                    points = getattr(query_res, "points", query_res)
                else:
                    points = await client.search(
                        collection_name=self.collection_name,
                        query_vector=query_emb,
                        query_filter=tenant_filter,
                        limit=top_k,
                    )

                chunks: list[DocumentChunk] = []
                for hit in points:
                    payload = hit.payload or {}
                    # Defense-in-depth tenant boundary post-filter.
                    if str(payload.get("tenant_id")) != tenant_id:
                        continue
                    meta = (
                        dict(payload.get("metadata", {}))
                        if isinstance(payload.get("metadata"), dict)
                        else {}
                    )
                    if "document_id" in payload and "document_id" not in meta:
                        meta["document_id"] = str(payload["document_id"])
                    if "chunk_index" in payload and "chunk_index" not in meta:
                        meta["chunk_index"] = payload["chunk_index"]
                    chunks.append(
                        DocumentChunk(
                            chunk_id=str(payload.get("chunk_id", hit.id)),
                            content=str(payload.get("content", "")),
                            tenant_id=tenant_id,
                            source=str(payload.get("source", "Qdrant Vector")),
                            metadata=meta,
                            score=round(float(hit.score), 4),
                        )
                    )
                chunks.sort(key=lambda x: (-x.score, x.chunk_id))
                return chunks
            except DimensionMismatchError:
                raise
            except Exception as exc:
                logger.warning("Qdrant search failed (%s)", exc)
                self._mark_unavailable()
                if not self._allow_memory_fallback:
                    raise VectorStoreUnavailableError(
                        "Qdrant vector store is unavailable during search."
                    ) from None
        elif not self._allow_memory_fallback:
            raise VectorStoreUnavailableError(
                "Qdrant vector store is unavailable during search."
            )

        # Isolated test-only double with hard tenant filter.
        tenant_entries = self._memory_vectors.get(tenant_id, {})
        scored_chunks: list[tuple[DocumentChunk, float]] = []
        for chunk, doc_emb in tenant_entries.values():
            if chunk.tenant_id != tenant_id:
                continue
            sim = _cosine_similarity(query_emb, doc_emb)
            chunk_copy = DocumentChunk(
                chunk_id=chunk.chunk_id,
                content=chunk.content,
                tenant_id=chunk.tenant_id,
                source=chunk.source,
                metadata=chunk.metadata.copy(),
                score=round(sim, 4),
            )
            scored_chunks.append((chunk_copy, sim))

        scored_chunks.sort(key=lambda x: (-x[1], x[0].chunk_id))
        return [c for c, _ in scored_chunks[:top_k]]

    async def delete_by_document_id(
        self,
        tenant_id: str,
        document_id: str,
        *,
        collection_name: str | None = None,
    ) -> None:
        """Delete all vector points scoped strictly to BOTH tenant_id AND document_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        if not document_id:
            raise ValueError("document_id is required")

        target_collection = collection_name or self.collection_name
        client = await self._get_client()
        if client is not None and self._is_qdrant_available:
            try:
                from qdrant_client.http import models

                delete_filter = models.Filter(
                    must=[
                        models.FieldCondition(
                            key="tenant_id",
                            match=models.MatchValue(value=tenant_id),
                        ),
                        models.FieldCondition(
                            key="document_id",
                            match=models.MatchValue(value=document_id),
                        ),
                    ]
                )
                await client.delete(
                    collection_name=target_collection,
                    points_selector=models.FilterSelector(filter=delete_filter),
                    wait=True,
                )
                return
            except Exception as exc:
                logger.warning("Qdrant delete failed (%s)", exc)
                self._mark_unavailable()
                if not self._allow_memory_fallback:
                    raise VectorStoreUnavailableError(
                        "Qdrant vector store is unavailable during delete."
                    ) from None
        elif not self._allow_memory_fallback:
            raise VectorStoreUnavailableError(
                "Qdrant vector store is unavailable during delete."
            )

        # Isolated test-only double delete strictly scoped to tenant_id and document_id.
        tenant_entries = self._memory_vectors.get(tenant_id, {})
        to_remove = [
            pid
            for pid, (chunk, _) in tenant_entries.items()
            if chunk.tenant_id == tenant_id
            and str(chunk.metadata.get("document_id", "")) == document_id
        ]
        for pid in to_remove:
            tenant_entries.pop(pid, None)
