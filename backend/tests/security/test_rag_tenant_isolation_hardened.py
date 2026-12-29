"""Unit tests for TASK RAG-13: Hardened Multi-Tenant Isolation Defense-in-Depth."""

import pytest

from app.rag.citations import CitationGenerator
from app.rag.context_envelope import ContextEnvelopeBuilder
from app.rag.context_selector import ContextSelector
from app.rag.embedding import TestOnlyFakeEmbeddingProvider
from app.rag.ingestion import DocumentIngestionPipeline, DocumentIngestRequest
from app.rag.models import DocumentChunk
from app.rag.retriever import DenseRetriever
from app.rag.vector_store import QdrantVectorStore


@pytest.mark.asyncio
async def test_tenant_isolation_in_ingestion_and_dense_retrieval() -> None:
    """Verify tenant data indexed under tenant-A is strictly inaccessible to tenant-B."""
    provider = TestOnlyFakeEmbeddingProvider(dimension=384)
    vstore = QdrantVectorStore(embedding_provider=provider, allow_memory_fallback=True)
    retriever = DenseRetriever(vector_store=vstore)
    ingestion = DocumentIngestionPipeline(retriever=retriever)

    req_a = DocumentIngestRequest(
        content="Secret merger acquisition target is AlphaCorp for 2 billion dollars.",
        source="M&A Private Briefing",
    )
    await ingestion.ingest(req_a, tenant_id="tenant-A", persist_catalog=False)

    req_b = DocumentIngestRequest(
        content="Public annual report showing standard operational metrics.",
        source="Public Report",
    )
    await ingestion.ingest(req_b, tenant_id="tenant-B", persist_catalog=False)

    res_b = await retriever.retrieve(
        query="Secret merger acquisition AlphaCorp",
        tenant_id="tenant-B",
        top_k=5,
    )

    for chunk in res_b.chunks:
        assert chunk.tenant_id == "tenant-B"
        assert "AlphaCorp" not in chunk.content
        assert "merger" not in chunk.content


def test_tenant_isolation_context_selector_guard() -> None:
    selector = ContextSelector()
    chunks = [
        DocumentChunk(
            chunk_id="chunk-legit",
            content="Tenant 1 financial statement.",
            tenant_id="tenant-1",
            source="Doc 1",
            score=0.9,
        ),
        DocumentChunk(
            chunk_id="chunk-foreign",
            content="Tenant 2 confidential data leaked by rogue candidate.",
            tenant_id="tenant-2",
            source="Doc 2",
            score=0.99,
        ),
    ]

    res = selector.select_context(
        candidates=chunks, query="confidential", tenant_id="tenant-1"
    )
    assert len(res.selected_chunks) == 1
    assert res.selected_chunks[0].chunk_id == "chunk-legit"
    assert "Tenant 2" not in res.formatted_context


def test_tenant_isolation_citations_filter() -> None:
    generator = CitationGenerator()
    passages = [
        DocumentChunk(
            chunk_id="chunk-valid",
            content="Revenue increased to $50,000,000 in Q3.",
            tenant_id="tenant-target",
            source="Target 10-Q",
        ),
    ]
    text = "Revenue was $50,000,000 in Q3."
    _, citations = generator.generate_citations(text, passages)
    assert len(citations) == 1
    assert citations[0].tenant_id == "tenant-target"


def test_tenant_isolation_context_envelope_tagging() -> None:
    builder = ContextEnvelopeBuilder()
    envelope = builder.assemble(
        system_instructions="System",
        task_constraints="Constraint",
        conversation_history="User: hi",
        verified_memory="Fact",
        retrieved_evidence="Evidence",
        user_query="Query",
        tenant_id="tenant-secure-boundary",
    )
    assert envelope.tenant_id == "tenant-secure-boundary"
