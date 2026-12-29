"""Unit tests for API embeddings, dimension safety, and deterministic Qdrant points."""

import json
import os
import uuid

import httpx
import pytest

from app.rag.embedding import (
    DimensionMismatchError,
    EmbeddingServiceError,
    GeminiEmbeddingProvider,
    OpenAIEmbeddingProvider,
    TestOnlyFakeEmbeddingProvider,
    get_embedding_provider,
    set_embedding_provider,
)
from app.rag.models import DocumentChunk
from app.rag.vector_store import (
    QdrantVectorStore,
    VectorStoreUnavailableError,
    build_collection_name,
    derive_point_id,
)


def _mock_client_factory(handler):
    def _factory(timeout_seconds: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            timeout=timeout_seconds,
        )

    return _factory


@pytest.mark.asyncio
async def test_gemini_embedding_provider_single_batch_and_errors() -> None:
    seen_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("x-goog-api-key", ""))
        body = json.loads(request.content)
        if request.url.path.endswith(":embedContent"):
            assert body["outputDimensionality"] in (4, 8)
            return httpx.Response(
                200, json={"embedding": {"values": [3.0, 4.0, 0.0, 0.0]}}
            )
        if request.url.path.endswith(":batchEmbedContents"):
            n = len(body["requests"])
            return httpx.Response(
                200,
                json={
                    "embeddings": [
                        {"values": [1.0, 0.0, 0.0, float(i)]} for i in range(n)
                    ]
                },
            )
        return httpx.Response(404)

    provider = GeminiEmbeddingProvider(
        model_name="text-embedding-004",
        dimension=4,
        api_key="test-gemini-key",
        http_client_factory=_mock_client_factory(handler),
    )
    vec = await provider.aembed_text("hello world")
    assert len(vec) == 4
    assert abs(sum(x * x for x in vec) - 1.0) < 1e-6
    assert seen_headers[0] == "test-gemini-key"

    batch = await provider.aembed_batch(["first", "second"])
    assert len(batch) == 2
    assert batch[0][3] == 0.0
    assert batch[1][3] > 0.0

    # Missing key raises EmbeddingServiceError
    no_key = GeminiEmbeddingProvider(dimension=4, api_key="")
    with pytest.raises(EmbeddingServiceError, match="GEMINI_API_KEY"):
        await no_key.aembed_text("hello")

    # Dimension mismatch raises DimensionMismatchError
    bad_dim = GeminiEmbeddingProvider(
        dimension=8,
        api_key="test-gemini-key",
        http_client_factory=_mock_client_factory(handler),
    )
    with pytest.raises(DimensionMismatchError):
        await bad_dim.aembed_text("hello")

    # Upstream HTTP 503 raises EmbeddingServiceError without leaking key
    fail_provider = GeminiEmbeddingProvider(
        dimension=4,
        api_key="super-secret-gemini-key",
        http_client_factory=_mock_client_factory(
            lambda _req: httpx.Response(503, text="overloaded")
        ),
    )
    with pytest.raises(EmbeddingServiceError) as exc_info:
        await fail_provider.aembed_text("hello")
    assert "super-secret-gemini-key" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_openai_embedding_provider_preserves_order_and_auth() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-openai-key"
        body = json.loads(request.content)
        assert body["model"] == "text-embedding-3-small"
        assert body["dimensions"] == 4
        # Intentionally return reversed order to verify index sorting.
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 2.0, 0.0, 0.0]},
                    {"index": 0, "embedding": [2.0, 0.0, 0.0, 0.0]},
                ]
            },
        )

    provider = OpenAIEmbeddingProvider(
        dimension=4,
        api_key="test-openai-key",
        http_client_factory=_mock_client_factory(handler),
    )
    batch = await provider.aembed_batch(["alpha", "beta"])
    assert len(batch) == 2
    assert abs(batch[0][0] - 1.0) < 1e-6
    assert abs(batch[1][1] - 1.0) < 1e-6

    no_key = OpenAIEmbeddingProvider(dimension=4, api_key="")
    with pytest.raises(EmbeddingServiceError, match="OPENAI_API_KEY"):
        await no_key.aembed_batch(["alpha"])


def test_test_fake_embedding_provider_guard() -> None:
    old_env = os.environ.get("ENVIRONMENT")
    try:
        os.environ["ENVIRONMENT"] = "production"
        with pytest.raises(RuntimeError, match="strictly prohibited in production"):
            TestOnlyFakeEmbeddingProvider()
    finally:
        if old_env is not None:
            os.environ["ENVIRONMENT"] = old_env
        else:
            os.environ.pop("ENVIRONMENT", None)


def test_collection_naming_and_deterministic_point_id() -> None:
    assert build_collection_name("gemini", 768) == "jakeai_docs_gemini_768"
    assert build_collection_name("openai", 1536) == "jakeai_docs_openai_1536"

    chunk1 = DocumentChunk(
        chunk_id="doc-chunk-001",
        content="Passage 1 content.",
        tenant_id="tenant-alpha",
        source="Annual Report",
        metadata={"document_id": "doc-001", "chunk_index": 0},
    )
    chunk2 = DocumentChunk(
        chunk_id="doc-chunk-001",
        content="Passage 1 content updated.",
        tenant_id="tenant-alpha",
        source="Annual Report",
        metadata={"document_id": "doc-001", "chunk_index": 0},
    )
    chunk_other = DocumentChunk(
        chunk_id="doc-chunk-002",
        content="Passage 2 content.",
        tenant_id="tenant-alpha",
        source="Annual Report",
        metadata={"document_id": "doc-001", "chunk_index": 1},
    )

    pid1 = derive_point_id(chunk1)
    pid2 = derive_point_id(chunk2)
    pid_other = derive_point_id(chunk_other)

    assert pid1 == pid2
    assert pid1 == str(uuid.uuid5(uuid.NAMESPACE_URL, "tenant-alpha:doc-001:0"))
    assert pid1 != pid_other


@pytest.mark.asyncio
async def test_vector_store_dimension_mismatch_and_no_fallback_error() -> None:
    provider = TestOnlyFakeEmbeddingProvider(dimension=384)
    with pytest.raises(DimensionMismatchError):
        QdrantVectorStore(dimension=128, embedding_provider=provider)

    strict_store = QdrantVectorStore(
        url="http://127.0.0.1:59997",
        embedding_provider=provider,
        allow_memory_fallback=False,
    )
    chunk = DocumentChunk(
        chunk_id="c1",
        content="No memory mirroring allowed",
        tenant_id="tenant-strict",
        source="doc.txt",
        metadata={"document_id": "doc-1", "chunk_index": 0},
    )
    with pytest.raises(VectorStoreUnavailableError):
        await strict_store.upsert([chunk])
    with pytest.raises(VectorStoreUnavailableError):
        await strict_store.search("memory", "tenant-strict")
    with pytest.raises(VectorStoreUnavailableError):
        await strict_store.delete_by_document_id("tenant-strict", "doc-1")


@pytest.mark.asyncio
async def test_repeat_indexing_idempotent_and_delete_by_doc_id() -> None:
    provider = TestOnlyFakeEmbeddingProvider(dimension=384)
    store = QdrantVectorStore(embedding_provider=provider, allow_memory_fallback=True)

    chunk = DocumentChunk(
        chunk_id="test-chunk-repeat",
        content="Initial content version 1.",
        tenant_id="tenant-repeat",
        source="Doc",
        metadata={"document_id": "doc-repeat", "chunk_index": 0},
    )
    await store.upsert([chunk])

    res1 = await store.search(
        query="Initial content", tenant_id="tenant-repeat", top_k=10
    )
    assert len(res1) == 1
    assert "version 1" in res1[0].content

    updated_chunk = DocumentChunk(
        chunk_id="test-chunk-repeat",
        content="Updated content version 2.",
        tenant_id="tenant-repeat",
        source="Doc",
        metadata={"document_id": "doc-repeat", "chunk_index": 0},
    )
    await store.upsert([updated_chunk])

    res2 = await store.search(
        query="Updated content", tenant_id="tenant-repeat", top_k=10
    )
    assert len(res2) == 1
    assert "version 2" in res2[0].content

    await store.delete_by_document_id("tenant-repeat", "doc-repeat")
    res3 = await store.search(
        query="Updated content", tenant_id="tenant-repeat", top_k=10
    )
    assert len(res3) == 0


def test_unsupported_embedding_provider_rejected() -> None:
    set_embedding_provider(None)
    with pytest.raises(ValueError, match="Unsupported EMBEDDING_PROVIDER"):
        get_embedding_provider("fastembed")
    assert get_embedding_provider() is not None
