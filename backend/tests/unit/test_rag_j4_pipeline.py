"""Focused J4 unit tests: multipart upload, dual-write failures, payload indexes, FinOps ledger."""

from __future__ import annotations

import io
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.repositories.rag_document_repo import RAGDocumentRepository
from app.db.session import get_db_session
from app.main import app
from app.rag.parsers import MAX_UPLOAD_BYTES
from app.rag.retriever import default_dense_retriever
from app.rag.vector_store import QdrantVectorStore, VectorStoreUnavailableError
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt


def _headers(tenant_id: str, sub: str = "j4-user") -> dict[str, str]:
    token = create_test_jwt(
        sub=sub,
        tenant_id=tenant_id,
        permissions=FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": f"Bearer {token}"}


def _make_pdf_bytes() -> bytes:
    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_qdrant_creates_keyword_payload_indexes_on_boot() -> None:
    store = QdrantVectorStore(collection_name="jakeai_docs_gemini_768")
    mock_client = AsyncMock()
    mock_client.collection_exists.return_value = False

    with patch("qdrant_client.AsyncQdrantClient", return_value=mock_client):
        client = await store._get_client()
    assert client is mock_client
    mock_client.create_collection.assert_awaited_once()
    indexed_fields = [
        call.kwargs["field_name"]
        for call in mock_client.create_payload_index.await_args_list
    ]
    assert indexed_fields == ["tenant_id", "document_id"]


def test_production_settings_reject_test_fake_embedding_provider() -> None:
    import base64
    import secrets

    def _b64() -> str:
        return base64.b64encode(secrets.token_bytes(32)).decode()

    with pytest.raises(ValueError, match="Production secrets"):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            JWT_SECRET_KEY=_b64(),
            JWT_KEY_ID="k1",
            IDENTITY_STATE_URL="https://iam.example.com/api/v1/identity/introspect",
            IDENTITY_STATE_KEY_ID="s1",
            IDENTITY_STATE_SECRET=_b64(),
            INTERNAL_GATEWAY_SECRET=secrets.token_hex(32),
            FINNAPIGO_SERVICE_SECRET=secrets.token_hex(32),
            AUDIT_HMAC_KEY=secrets.token_hex(32),
            BYOK_MASTER_KEY=_b64(),
            BYOK_MASTER_KEY_ID="b1",
            DATABASE_URL="postgresql+asyncpg://u:p@db.example.com:5432/jakeai",
            BYOK_STORAGE_BACKEND="sql",
            EMBEDDING_PROVIDER="test_fake",
        )


@pytest.mark.asyncio
async def test_multipart_uploads_validation_and_traversal_sanitization() -> None:
    tenant_id = f"tenant-j4-mp-{uuid.uuid4().hex[:8]}"
    headers = _headers(tenant_id)
    pdf_bytes = _make_pdf_bytes()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Valid .txt with traversal filename sanitized
        r_txt = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={
                "file": (
                    "../../etc/notes.txt",
                    b"Quarterly revenue grew 22% year over year.",
                    "text/plain",
                )
            },
        )
        assert r_txt.status_code == 201
        assert r_txt.json()["filename"] == "notes.txt"
        assert r_txt.json()["status"] == "ready"

        # 2. Valid .md upload
        r_md = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={
                "file": (
                    "guide.md",
                    b"# Deployment\n\nSingle container dense RAG.",
                    "text/markdown",
                )
            },
        )
        assert r_md.status_code == 201
        assert r_md.json()["filename"] == "guide.md"

        # 3. Valid binary .pdf upload
        r_pdf = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_pdf.status_code == 201
        assert r_pdf.json()["filename"] == "report.pdf"

        # 4. Fake .pdf missing %PDF magic bytes -> 400
        r_bad_pdf = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={"file": ("fake.pdf", b"not actually a pdf", "application/pdf")},
        )
        assert r_bad_pdf.status_code == 400
        assert "%PDF" in r_bad_pdf.json()["detail"]

        # 5. Unsupported extension -> 400
        r_exe = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={"file": ("bad.exe", b"MZ...", "application/octet-stream")},
        )
        assert r_exe.status_code == 400

        # 6. Empty file -> 400
        r_empty = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={"file": ("empty.txt", b"", "text/plain")},
        )
        assert r_empty.status_code == 400

        # 7. Oversize file (>10 MB) -> 413
        r_big = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            files={"file": ("huge.txt", b"a" * (MAX_UPLOAD_BYTES + 1), "text/plain")},
        )
        assert r_big.status_code == 413


@pytest.mark.asyncio
async def test_dual_write_failure_states_on_ingest_and_delete() -> None:
    tenant_id = f"tenant-j4-dw-{uuid.uuid4().hex[:8]}"
    headers = _headers(tenant_id)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Ingest failure marks row 'failed' and returns 503.
        with patch.object(
            default_dense_retriever.vector_store,
            "upsert",
            side_effect=VectorStoreUnavailableError("Qdrant unavailable"),
        ):
            r_fail = await client.post(
                "/api/v1/rag/ingest",
                headers=headers,
                json={"source": "broken.txt", "content": "Cannot be indexed"},
            )
        assert r_fail.status_code == 503

        async with get_db_session() as session:
            rows = await RAGDocumentRepository(session).list_documents(tenant_id)
        assert len(rows) == 1
        assert rows[0].status == "failed"
        assert rows[0].error_message is not None

        # Successful ingest followed by failing delete retains row in 'deleting' state.
        r_ok = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            json={"source": "retry-delete.txt", "content": "Valid document content"},
        )
        assert r_ok.status_code == 201
        doc_id = uuid.UUID(r_ok.json()["id"])

        with patch.object(
            default_dense_retriever.vector_store,
            "delete_by_document_id",
            side_effect=VectorStoreUnavailableError("Delete failed"),
        ):
            r_del_fail = await client.delete(
                f"/api/v1/rag/documents/{doc_id}", headers=headers
            )
        assert r_del_fail.status_code == 503

        async with get_db_session() as session:
            row = await RAGDocumentRepository(session).get_document(tenant_id, doc_id)
            visible = await RAGDocumentRepository(session).list_documents(
                tenant_id, include_deleting=False
            )
        assert row is not None and row.status == "deleting"
        assert row.error_message is not None
        assert all(r.id != doc_id for r in visible)


@pytest.mark.asyncio
async def test_rag_generate_writes_finops_ledger_and_refunds_on_failure() -> None:
    tenant_id = f"tenant-j4-finops-{uuid.uuid4().hex[:8]}"
    headers = _headers(tenant_id)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        ing = await client.post(
            "/api/v1/rag/ingest",
            headers=headers,
            json={
                "source": "ledger.txt",
                "content": "Q4 net profit was $12,000,000 with 30% margin.",
            },
        )
        assert ing.status_code == 201

        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(
                return_value="Q4 net profit was $12,000,000 with 30% margin."
            ),
        ):
            r_ok = await client.post(
                "/api/v1/rag/generate",
                headers=headers,
                json={"query": "What was Q4 net profit?"},
            )
        assert r_ok.status_code == 200

        async with get_db_session() as session:
            entries = await FinOpsRepository(session).list_ledger_entries(tenant_id)
        assert len(entries) == 1
        assert entries[0].source == "rag"
        assert entries[0].input_tokens > 0
        assert entries[0].output_tokens > 0

        # Provider failure returns 503 and does NOT add a second billed ledger entry.
        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(return_value=None),
        ):
            r_fail = await client.post(
                "/api/v1/rag/generate",
                headers=headers,
                json={"query": "What was Q4 net profit?"},
            )
        assert r_fail.status_code == 503

        async with get_db_session() as session:
            entries_after = await FinOpsRepository(session).list_ledger_entries(
                tenant_id
            )
        assert len(entries_after) == 1
