"""Verification test suite for R-FUNC-02: Lean Dense RAG Behavior (v1.0)."""

from __future__ import annotations

import base64
import io
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.rag.citations import CitationGenerator
from app.rag.context_selector import ContextSelector
from app.rag.embedding import EmbeddingProvider, TestOnlyFakeEmbeddingProvider
from app.rag.grounding import GroundingVerifier
from app.rag.ingestion import DocumentIngestionPipeline, DocumentIngestRequest
from app.rag.models import AbstentionReason, ClaimEntailment, DocumentChunk
from app.rag.parsers import (
    MarkdownParser,
    PDFParser,
    PlainTextParser,
    UnsupportedDocumentTypeError,
    get_parser,
)
from app.rag.pipeline import RAGPipeline
from app.rag.retriever import DenseRetriever
from app.rag.vector_store import QdrantVectorStore


@pytest.fixture
def test_embedding_provider() -> EmbeddingProvider:
    return TestOnlyFakeEmbeddingProvider(dimension=384)


@pytest.fixture
def auth_headers() -> dict[str, str]:
    from tests.fixtures.auth import FULL_TEST_PERMISSIONS
    from tests.fixtures.auth import create_test_jwt as v1_fixture_jwt

    token = v1_fixture_jwt(
        sub="test-rag-admin",
        tenant_id="tenant-rf2-main",
        roles=["tenant_admin"],
        permissions=FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": "Bearer " + token}


@pytest.mark.asyncio
async def test_txt_document_full_path(
    test_embedding_provider: EmbeddingProvider,
) -> None:
    parser = PlainTextParser()
    raw_data = b"ACME Corp\x00 Fiscal Year 2026.\r\nTotal gross revenue reported at $120,000,000.\tOperating profit margin is 32.5%."
    parsed = parser.parse_bytes(raw_data, filename="financials.txt")
    assert "\x00" not in parsed.content
    assert "\r\n" not in parsed.content
    assert "$120,000,000" in parsed.content

    vstore = QdrantVectorStore(
        embedding_provider=test_embedding_provider, allow_memory_fallback=True
    )
    retriever = DenseRetriever(vector_store=vstore)
    ingestion = DocumentIngestionPipeline(retriever=retriever)
    resp = await ingestion.ingest(
        DocumentIngestRequest(content=parsed.content, source="financials.txt"),
        tenant_id="tenant-txt-test",
        persist_catalog=False,
    )
    assert resp.status == "ready"
    assert resp.indexed_chunks >= 1

    results = await retriever.retrieve(
        query="gross revenue operating profit margin",
        tenant_id="tenant-txt-test",
        top_k=2,
    )
    assert len(results.chunks) >= 1
    assert "$120,000,000" in results.chunks[0].content


@pytest.mark.asyncio
async def test_markdown_document_full_path(
    test_embedding_provider: EmbeddingProvider,
) -> None:
    md_text = (
        "# JakeAI Cloud Architecture\n\n"
        "JakeAI provides unified agent execution.\n\n"
        "## Ingestion Subsystem\n\n"
        "```python\n"
        "# ignored heading inside code fence\n"
        "def configure_pipeline():\n"
        "    return True\n"
        "```\n"
    )
    parsed = MarkdownParser().parse_text(md_text, filename="architecture.md")
    assert parsed.mime_type == "text/markdown"
    assert parsed.metadata["headings"] == [
        "JakeAI Cloud Architecture",
        "Ingestion Subsystem",
    ]

    vstore = QdrantVectorStore(
        embedding_provider=test_embedding_provider, allow_memory_fallback=True
    )
    pipeline = RAGPipeline(retriever=DenseRetriever(vector_store=vstore))
    await pipeline.ingest_document(
        DocumentIngestRequest(
            content=parsed.content, source="architecture.md", metadata=parsed.metadata
        ),
        tenant_id="tenant-md-test",
        persist_catalog=False,
    )
    query_res = await pipeline.retrieve_candidates(
        query="configure_pipeline", tenant_id="tenant-md-test", top_k=3
    )
    assert len(query_res.chunks) >= 1


@pytest.mark.asyncio
async def test_pdf_document_extraction_and_base64() -> None:
    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=300, height=300)
    writer.add_blank_page(width=300, height=300)
    buf = io.BytesIO()
    writer.write(buf)
    pdf_bytes = buf.getvalue()

    parser = PDFParser()
    parsed = parser.parse_bytes(pdf_bytes, filename="quarterly_report.pdf")
    assert parsed.mime_type == "application/pdf"
    assert parsed.metadata["total_pages"] == 2

    b64_pdf = base64.b64encode(pdf_bytes).decode("ascii")
    parsed_b64 = parser.parse_text(b64_pdf, filename="base64_report.pdf")
    assert parsed_b64.metadata["total_pages"] == 2


@pytest.mark.asyncio
async def test_empty_malformed_and_unsupported_documents(
    test_embedding_provider: EmbeddingProvider,
) -> None:
    vstore = QdrantVectorStore(
        embedding_provider=test_embedding_provider, allow_memory_fallback=True
    )
    ingestion = DocumentIngestionPipeline(retriever=DenseRetriever(vector_store=vstore))

    resp_empty = await ingestion.ingest(
        DocumentIngestRequest(content="   \n\n\t   ", source="empty.txt"),
        tenant_id="tenant-empty",
        persist_catalog=False,
    )
    assert resp_empty.indexed_chunks == 0
    assert resp_empty.chunk_ids == []

    with pytest.raises(ValueError, match="Failed to read PDF file"):
        PDFParser().parse_bytes(b"%PDF-1.4 corrupted bytes", filename="bad.pdf")

    with pytest.raises(UnsupportedDocumentTypeError):
        get_parser("malicious.exe")


@pytest.mark.asyncio
async def test_repeated_indexing_idempotent(
    test_embedding_provider: EmbeddingProvider,
) -> None:
    tenant_id = f"tenant-dedup-{uuid.uuid4().hex[:8]}"
    vstore = QdrantVectorStore(
        embedding_provider=test_embedding_provider, allow_memory_fallback=True
    )
    ingestion = DocumentIngestionPipeline(retriever=DenseRetriever(vector_store=vstore))
    req = DocumentIngestRequest(
        content="Recurring subscription revenue reached $15,000,000 in Q2.",
        source="mrr.txt",
        metadata={"document_id": "doc-mrr"},
    )
    await ingestion.ingest(req, tenant_id=tenant_id, persist_catalog=False)
    await ingestion.ingest(req, tenant_id=tenant_id, persist_catalog=False)
    hits = await vstore.search(
        query="Recurring subscription revenue", tenant_id=tenant_id, top_k=10
    )
    assert len(hits) == 1
    assert "$15,000,000" in hits[0].content


@pytest.mark.asyncio
async def test_grounding_citations_and_conflicting_evidence() -> None:
    verifier = GroundingVerifier()
    passages = [
        DocumentChunk(
            chunk_id="chunk-prelim",
            content="ACME Corp preliminary financial filing reported revenue of $50,000,000 for Q3.",
            tenant_id="tenant-audit",
            source="Preliminary 8-K",
        ),
        DocumentChunk(
            chunk_id="chunk-audited",
            content="ACME Corp audited financial statement restated revenue of $42,000,000 for Q3.",
            tenant_id="tenant-audit",
            source="Audited 10-Q",
        ),
    ]
    res = verifier.verify_claim(
        "ACME Corp reported revenue of $50,000,000 for Q3.", passages
    )
    assert res.entailment == ClaimEntailment.UNCERTAIN

    generator = CitationGenerator()
    cleaned, cites = generator.generate_citations(
        "ACME Corp preliminary revenue was $50,000,000 for Q3 [^99].", passages[:1]
    )
    assert "[^99]" not in cleaned
    assert len(cites) == 1

    selector = ContextSelector()
    ctx = selector.select_context(
        candidates=[passages[0]], query="revenue", tenant_id="other-tenant"
    )
    assert len(ctx.selected_chunks) == 0


@pytest.mark.asyncio
async def test_http_api_endpoints_complete_boundary(
    auth_headers: dict[str, str],
) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. JSON ingest
        resp_sync = await client.post(
            "/api/v1/rag/ingest",
            json={
                "content": "Global payments division reported transaction volume of $95,000,000 in July.",
                "source": "Payments_July.txt",
            },
            headers=auth_headers,
        )
        assert resp_sync.status_code == 201
        doc_id = resp_sync.json()["id"]
        assert resp_sync.json()["status"] == "ready"
        assert resp_sync.json()["tenant_id"] == "tenant-rf2-main"

        # 2. List documents
        resp_list = await client.get("/api/v1/rag/documents", headers=auth_headers)
        assert resp_list.status_code == 200
        assert any(d["id"] == doc_id for d in resp_list.json()["documents"])

        # 3. Reject unsupported format
        resp_invalid = await client.post(
            "/api/v1/rag/ingest",
            json={"content": "bin", "source": "malicious.exe"},
            headers=auth_headers,
        )
        assert resp_invalid.status_code == 400

        # 4. Query
        resp_query = await client.post(
            "/api/v1/rag/query",
            json={"query": "payments transaction volume July", "select_context": True},
            headers=auth_headers,
        )
        assert resp_query.status_code == 200
        assert "$95,000,000" in resp_query.json()["selected_context"]

        # 5. Generate (success)
        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(
                return_value="Payments transaction volume in July reached $95,000,000."
            ),
        ):
            resp_gen = await client.post(
                "/api/v1/rag/generate",
                json={"query": "What was the payments transaction volume in July?"},
                headers=auth_headers,
            )
        assert resp_gen.status_code == 200
        assert resp_gen.json()["status"] == "SUCCESS"

        # 6. Generate (provider failure -> 503)
        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(side_effect=RuntimeError("Provider 503")),
        ):
            resp_fail = await client.post(
                "/api/v1/rag/generate",
                json={"query": "What was the payments transaction volume in July?"},
                headers=auth_headers,
            )
        assert resp_fail.status_code == 503

        # 7. Generate abstention when no docs for fresh tenant
        from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt

        empty_headers = {
            "Authorization": "Bearer "
            + create_test_jwt(
                sub="empty-u",
                tenant_id=f"tenant-empty-{uuid.uuid4().hex[:6]}",
                permissions=FULL_TEST_PERMISSIONS,
            )
        }
        resp_empty = await client.post(
            "/api/v1/rag/generate",
            json={"query": "Anything"},
            headers=empty_headers,
        )
        assert resp_empty.status_code == 200
        assert (
            resp_empty.json()["abstention_reason"]
            == AbstentionReason.NO_RELEVANT_EVIDENCE.value
        )

        # 8. Delete document
        resp_del = await client.delete(
            f"/api/v1/rag/documents/{doc_id}", headers=auth_headers
        )
        assert resp_del.status_code == 200
        assert resp_del.json()["deleted"] is True

        resp_list_after = await client.get(
            "/api/v1/rag/documents", headers=auth_headers
        )
        assert all(d["id"] != doc_id for d in resp_list_after.json()["documents"])
