"""Lean Dense RAG Pipeline Integration Test Suite (v1.0)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.rag.citations import CitationGenerator
from app.rag.context_selector import ContextSelector
from app.rag.embedding import TestOnlyFakeEmbeddingProvider
from app.rag.grounding import GroundingVerifier
from app.rag.ingestion import DocumentIngestionPipeline, DocumentIngestRequest
from app.rag.models import AbstentionReason, DocumentChunk, RAGGenerationResult
from app.rag.pipeline import RAGPipeline
from app.rag.retriever import DenseRetriever
from app.rag.vector_store import QdrantVectorStore, VectorStoreUnavailableError


@pytest.fixture
def fake_embedding_provider() -> TestOnlyFakeEmbeddingProvider:
    return TestOnlyFakeEmbeddingProvider(dimension=128)


@pytest.fixture
def dense_retriever(
    fake_embedding_provider: TestOnlyFakeEmbeddingProvider,
) -> DenseRetriever:
    store = QdrantVectorStore(
        collection_name=f"test_rag_{uuid.uuid4().hex[:8]}",
        embedding_provider=fake_embedding_provider,
        allow_memory_fallback=True,
    )
    return DenseRetriever(vector_store=store)


@pytest.mark.asyncio
class TestRAGPipelineIntegration:
    async def test_document_ingestion_and_dense_retrieval(
        self, dense_retriever: DenseRetriever
    ) -> None:
        ingestion = DocumentIngestionPipeline(retriever=dense_retriever)
        tenant_id = f"tenant-rag-{uuid.uuid4().hex[:8]}"

        request = DocumentIngestRequest(
            content=(
                "Acme Corp reported Q3 2024 financial results today. "
                "Total enterprise revenue reached $250 million, representing 15% YoY growth. "
                "Operating expenses were $180 million, generating EBITDA of $70 million."
            ),
            source="Q3_2024_Earnings.txt",
            chunk_size=200,
            chunk_overlap=20,
        )
        ingest_res = await ingestion.ingest(
            request=request, tenant_id=tenant_id, persist_catalog=False
        )
        assert ingest_res.status == "ready"
        assert ingest_res.indexed_chunks >= 1

        retrieval_res = await dense_retriever.retrieve(
            query="What was Acme Corp Q3 EBITDA?",
            tenant_id=tenant_id,
            top_k=3,
        )
        assert retrieval_res.retrieval_mode == "dense_only"
        assert retrieval_res.degraded is False
        assert len(retrieval_res.chunks) >= 1
        assert all(c.tenant_id == tenant_id for c in retrieval_res.chunks)

    async def test_context_selection_and_evidence_deduplication(self) -> None:
        selector = ContextSelector()
        tenant_id = "tenant-context-1"
        chunks = [
            DocumentChunk(
                chunk_id="c1",
                tenant_id=tenant_id,
                content="Q3 2024 EBITDA reached $70 million, up from $60 million in Q2.",
                source="Doc1",
                score=0.92,
            ),
            DocumentChunk(
                chunk_id="c2",
                tenant_id=tenant_id,
                content="Q3 2024 EBITDA reached $70 million, up from $60 million in Q2.",
                source="Doc1",
                score=0.89,
            ),
            DocumentChunk(
                chunk_id="c3",
                tenant_id=tenant_id,
                content="Cash reserves stood at $120 million at the close of Q3 2024.",
                source="Doc2",
                score=0.85,
            ),
        ]
        result = selector.select_context(
            candidates=chunks,
            query="EBITDA and cash reserves for Q3",
            tenant_id=tenant_id,
            max_tokens=300,
        )
        assert "c1" in [c.chunk_id for c in result.selected_chunks]
        assert result.selected_tokens <= 300

    async def test_grounding_verifier_and_citation_generation(self) -> None:
        verifier = GroundingVerifier()
        citation_gen = CitationGenerator()
        tenant_id = "tenant-verify-1"
        passages = [
            DocumentChunk(
                chunk_id="chunk-ebitda",
                tenant_id=tenant_id,
                content="Operating expenses were $180 million, generating EBITDA of $70 million.",
                source="2024_10Q.pdf",
            )
        ]
        answer = (
            "EBITDA reached $70 million while operating expenses were $180 million."
        )
        _annotated, citations = citation_gen.generate_citations(
            text=answer, passages=passages, tenant_id=tenant_id
        )
        assert len(citations) >= 1
        assert citations[0].chunk_id == "chunk-ebitda"

        grounding_res = verifier.verify(
            text=answer, passages=passages, tenant_id=tenant_id
        )
        assert grounding_res.is_grounded is True

    async def test_end_to_end_rag_pipeline_answer_generation(
        self, dense_retriever: DenseRetriever
    ) -> None:
        tenant_id = f"tenant-pipeline-{uuid.uuid4().hex[:8]}"
        chunk = DocumentChunk(
            chunk_id=f"chunk-{uuid.uuid4().hex[:6]}",
            tenant_id=tenant_id,
            content="Operating margin expanded to 28% with total revenue of $250 million.",
            source="AnnualReport.pdf",
            metadata={"document_id": "doc-10k", "chunk_index": 0},
        )
        await dense_retriever.index_documents([chunk])
        pipeline = RAGPipeline(retriever=dense_retriever)

        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(
                return_value="Total revenue was $250 million with an operating margin of 28%."
            ),
        ):
            result: RAGGenerationResult = await pipeline.generate_grounded_answer(
                query="What was the total revenue and operating margin?",
                tenant_id=tenant_id,
            )

        assert result.status == "SUCCESS"
        assert result.tenant_id == tenant_id
        assert "250 million" in result.answer or "28%" in result.answer
        assert result.latency_ms >= 0

    async def test_retrieval_unavailable_returns_retrieval_failure_abstention(
        self, dense_retriever: DenseRetriever
    ) -> None:
        pipeline = RAGPipeline(retriever=dense_retriever)
        with patch.object(
            dense_retriever.vector_store,
            "search",
            side_effect=VectorStoreUnavailableError("Qdrant down"),
        ):
            res = await pipeline.generate_grounded_answer(
                query="Any query",
                tenant_id="ten-total-fail",
            )
        assert res.status == "ABSTAINED"
        assert res.abstention_reason == AbstentionReason.RETRIEVAL_FAILURE

    async def test_contradictory_claim_rejected(self) -> None:
        verifier = GroundingVerifier()
        verified_passage = DocumentChunk(
            chunk_id="chunk-verified",
            tenant_id="ten-verify-contra",
            content="Total enterprise revenue was $100 million in fiscal year 2024.",
            source="10K.pdf",
        )
        verification = verifier.verify(
            text="Total enterprise revenue was $500 million in fiscal year 2024.",
            passages=[verified_passage],
            tenant_id="ten-verify-contra",
        )
        assert verification.is_grounded is False
