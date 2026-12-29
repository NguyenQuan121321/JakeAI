"""Unit and integration tests for Lean Dense RAG engine and endpoints."""

import pytest

from app.rag.citations import CitationGenerator
from app.rag.context_selector import ContextSelector
from app.rag.ingestion import (
    DocumentIngestionPipeline,
    DocumentIngestRequest,
)
from app.rag.models import DocumentChunk
from app.rag.pipeline import RAGPipeline
from app.rag.retriever import DenseRetriever
from app.rag.vector_store import QdrantVectorStore


@pytest.fixture
def sample_chunks() -> list[DocumentChunk]:
    """Provide sample financial document chunks across multiple tenants."""
    return [
        DocumentChunk(
            chunk_id="chunk-acme-01",
            content=(
                "ACME Corp reported Q3 gross revenue of $5,000,000 "
                "and operating expenses of $3,200,000."
            ),
            tenant_id="tenant-acme",
            source="ACME Q3 Financial Statement",
            metadata={"document_id": "doc-acme-1", "chunk_index": 0},
        ),
        DocumentChunk(
            chunk_id="chunk-acme-02",
            content=(
                "ACME Corp operating margin is 36.0% with positive cash "
                "flow of $1,800,000."
            ),
            tenant_id="tenant-acme",
            source="ACME Q3 Executive Summary",
            metadata={"document_id": "doc-acme-2", "chunk_index": 0},
        ),
        DocumentChunk(
            chunk_id="chunk-globex-01",
            content=(
                "Globex Corporation reported revenue of $8,500,000 "
                "with expenses of $6,000,000."
            ),
            tenant_id="tenant-globex",
            source="Globex Annual Filing",
            metadata={"document_id": "doc-globex-1", "chunk_index": 0},
        ),
    ]


@pytest.mark.asyncio
async def test_qdrant_vector_store_dense_search(
    sample_chunks: list[DocumentChunk],
) -> None:
    store = QdrantVectorStore(allow_memory_fallback=True)
    await store.upsert(sample_chunks)

    results = await store.search(
        query="operating margin cash flow",
        tenant_id="tenant-acme",
        top_k=2,
    )
    assert len(results) >= 1
    assert all(r.tenant_id == "tenant-acme" for r in results)
    assert results[0].score >= 0.0


@pytest.mark.asyncio
async def test_dense_retriever_pipeline(
    sample_chunks: list[DocumentChunk],
) -> None:
    retriever = DenseRetriever(
        vector_store=QdrantVectorStore(allow_memory_fallback=True)
    )
    await retriever.index_documents(sample_chunks)

    result = await retriever.retrieve(
        query="gross revenue",
        tenant_id="tenant-acme",
        top_k=2,
    )
    assert result.tenant_id == "tenant-acme"
    assert result.retrieval_mode == "dense_only"
    assert result.degraded is False
    assert len(result.chunks) >= 1
    assert all(chunk.tenant_id == "tenant-acme" for chunk in result.chunks)


def test_citation_generator(sample_chunks: list[DocumentChunk]) -> None:
    generator = CitationGenerator()
    text = (
        "ACME Corp reported Q3 gross revenue of $5,000,000. Operating margin is 36.0%."
    )
    annotated_text, citations = generator.generate_citations(text, sample_chunks)
    assert len(citations) >= 1
    assert "[^1]" in annotated_text
    assert citations[0].tenant_id == "tenant-acme"


@pytest.mark.asyncio
async def test_document_ingestion_pipeline_end_to_end() -> None:
    retriever = DenseRetriever(
        vector_store=QdrantVectorStore(allow_memory_fallback=True)
    )
    pipeline = DocumentIngestionPipeline(retriever=retriever)

    long_text = (
        "Enterprise Quarter 3 Financial Review.\n\n"
        "Net revenue reached $12,400,000 for the third fiscal quarter. "
        "Operating costs were reported at $7,800,000. "
        "Operating profit stood at $4,600,000 with a 37.1% operating margin.\n\n"
        "Guidance for Quarter 4 projects further revenue expansion to $14,000,000 "
        "driven by cloud software growth."
    )

    request = DocumentIngestRequest(
        content=long_text,
        source="Q3 Report 2026",
        metadata={"category": "financial_filing", "department": "investor_relations"},
        chunk_size=150,
        chunk_overlap=30,
    )

    response = await pipeline.ingest(
        request=request,
        tenant_id="tenant-ingest-test",
        persist_catalog=False,
    )

    assert response.status == "ready"
    assert response.indexed_chunks >= 2
    assert len(response.chunk_ids) == response.indexed_chunks
    assert response.tenant_id == "tenant-ingest-test"
    assert response.source == "Q3 Report 2026"

    retrieved = await retriever.retrieve(
        query="operating margin net revenue",
        tenant_id="tenant-ingest-test",
        top_k=3,
    )
    assert len(retrieved.chunks) >= 1
    assert all(c.tenant_id == "tenant-ingest-test" for c in retrieved.chunks)


def test_context_selector_deduplication_and_budget() -> None:
    chunks = [
        DocumentChunk(
            chunk_id="chk-1",
            content="Alpha Corporation Q3 revenue was $100M with profit $30M.",
            tenant_id="tenant-cs-test",
            source="Alpha 10-Q",
            score=0.95,
        ),
        DocumentChunk(
            chunk_id="chk-2",
            content="Alpha Corporation Q3 revenue was $100M with profit $30M.",
            tenant_id="tenant-cs-test",
            source="Alpha Press Release",
            score=0.90,
        ),
        DocumentChunk(
            chunk_id="chk-3",
            content="Random irrelevant cafeteria menu notice for lunch.",
            tenant_id="tenant-cs-test",
            source="Cafeteria Notice",
            score=0.10,
        ),
    ]

    selector = ContextSelector(min_relative_score=0.30, redundancy_threshold=0.60)
    res = selector.select_context(
        candidates=chunks, query="revenue profit", tenant_id="tenant-cs-test"
    )
    assert len(res.selected_chunks) == 1
    assert res.selected_chunks[0].chunk_id == "chk-1"
    assert res.tokens_saved > 0
    assert res.reduction_ratio > 0.30
    assert "$100M" in res.formatted_context
    assert "[1] Source: Alpha 10-Q" in res.formatted_context


@pytest.mark.asyncio
async def test_rag_pipeline_retrieve_and_select() -> None:
    retriever = DenseRetriever(
        vector_store=QdrantVectorStore(allow_memory_fallback=True)
    )
    pipeline = RAGPipeline(retriever=retriever)
    req = DocumentIngestRequest(
        content="Enterprise software ARR reached $250,000,000 with 115% net dollar retention.",
        source="ARR Report 2026",
    )
    await pipeline.ingest_document(
        request=req, tenant_id="tenant-pipe-test", persist_catalog=False
    )

    retrieval, selection = await pipeline.retrieve_and_select_context(
        query="ARR net dollar retention",
        tenant_id="tenant-pipe-test",
        max_context_tokens=500,
    )
    assert retrieval.tenant_id == "tenant-pipe-test"
    assert len(selection.selected_chunks) >= 1
    assert "$250,000,000" in selection.formatted_context
    assert selection.selected_chunks[0].tenant_id == "tenant-pipe-test"


@pytest.mark.asyncio
async def test_rag_pipeline_generate_grounded_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    import app.rag.pipeline as pipeline_mod

    retriever = DenseRetriever(
        vector_store=QdrantVectorStore(allow_memory_fallback=True)
    )
    pipeline = RAGPipeline(retriever=retriever)
    req = DocumentIngestRequest(
        content="Quarterly dividend declared at $0.85 per share payable on October 15, 2026.",
        source="Dividend Notice",
    )
    await pipeline.ingest_document(
        request=req, tenant_id="tenant-gen-test", persist_catalog=False
    )

    monkeypatch.setattr(
        pipeline_mod,
        "call_upstream_llm",
        AsyncMock(
            return_value="Quarterly dividend declared at $0.85 per share payable on October 15, 2026."
        ),
    )

    gen_res = await pipeline.generate_grounded_answer(
        query="What is the dividend declared per share and payment date?",
        tenant_id="tenant-gen-test",
    )
    assert gen_res.tenant_id == "tenant-gen-test"
    assert len(gen_res.answer) > 0
    assert "$0.85" in gen_res.answer or "0.85" in gen_res.answer
    assert gen_res.context_selection.selected_tokens > 0
    assert gen_res.usage.get("input_tokens", 0) > 0


@pytest.mark.asyncio
async def test_rag_api_endpoints_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient

    import app.rag.pipeline as pipeline_mod
    from app.main import app
    from tests.fixtures.auth import create_test_jwt

    token = create_test_jwt(
        tenant_id="tenant-api-rag", permissions=["rag:read", "rag:write", "chat:write"]
    )
    headers = {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(
        pipeline_mod,
        "call_upstream_llm",
        AsyncMock(
            return_value="Cloud division achieved $75,000,000 in Q3 revenue with 48% gross margin."
        ),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ingest_payload = {
            "content": "Cloud division achieved $75,000,000 in Q3 revenue with 48% gross margin.",
            "source": "Cloud Division Report",
        }
        ingest_resp = await client.post(
            "/api/v1/rag/ingest", json=ingest_payload, headers=headers
        )
        assert ingest_resp.status_code == 201
        assert ingest_resp.json()["indexed_chunks"] >= 1

        query_payload = {
            "query": "Cloud revenue gross margin",
            "select_context": True,
            "max_context_tokens": 600,
        }
        query_resp = await client.post(
            "/api/v1/rag/query", json=query_payload, headers=headers
        )
        assert query_resp.status_code == 200
        query_data = query_resp.json()
        assert query_data["tenant_id"] == "tenant-api-rag"
        assert len(query_data["chunks"]) >= 1
        assert query_data["selected_context"] is not None
        assert "$75,000,000" in query_data["selected_context"]

        gen_payload = {
            "query": "What was Cloud revenue and gross margin?",
            "max_context_tokens": 600,
        }
        gen_resp = await client.post(
            "/api/v1/rag/generate", json=gen_payload, headers=headers
        )
        assert gen_resp.status_code == 200
        gen_data = gen_resp.json()
        assert gen_data["tenant_id"] == "tenant-api-rag"
        assert len(gen_data["answer"]) > 0
        assert gen_data["context_tokens"] > 0

        # Upstream provider returning None must return honest HTTP 503
        monkeypatch.setattr(
            pipeline_mod, "call_upstream_llm", AsyncMock(return_value=None)
        )
        fail_resp = await client.post(
            "/api/v1/rag/generate", json=gen_payload, headers=headers
        )
        assert fail_resp.status_code == 503
