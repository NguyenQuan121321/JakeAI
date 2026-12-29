"""Real-service J4 RAG integration tests (PostgreSQL 16 + Qdrant)."""

from __future__ import annotations

import io
import os
import socket
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from qdrant_client import AsyncQdrantClient

from app.db.repositories.finops_repo import FinOpsRepository
from app.db.session import get_db_session
from app.main import app
from app.rag.retriever import default_dense_retriever
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt


def _qdrant_reachable() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 6333), timeout=0.5):
            return True
    except OSError:
        return False


def _postgres_configured() -> bool:
    return os.environ.get("DATABASE_URL", "").startswith("postgresql")


def _headers(tenant_id: str, sub: str = "j4-int-user") -> dict[str, str]:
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


def test_j4_repo_excludes_fastembed_onnx_and_vendor() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    assert not (repo_root / "backend" / "vendor").exists()
    reqs = (
        (repo_root / "backend" / "requirements.txt").read_text(encoding="utf-8").lower()
    )
    assert "fastembed" not in reqs
    assert "onnxruntime" not in reqs
    assert "pillow" not in reqs


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (_qdrant_reachable() and _postgres_configured()),
    reason="Requires real PostgreSQL 16 and Qdrant service containers",
)
async def test_j4_end_to_end_real_postgres_and_qdrant() -> None:
    tenant_a = f"tenant-j4a-{uuid.uuid4().hex[:8]}"
    tenant_b = f"tenant-j4b-{uuid.uuid4().hex[:8]}"
    headers_a = _headers(tenant_a)
    headers_b = _headers(tenant_b)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Multipart upload .txt, .md, and .pdf
        r_txt = await client.post(
            "/api/v1/rag/ingest",
            headers=headers_a,
            files={
                "file": (
                    "earnings.txt",
                    b"Tenant Alpha annual revenue reached $88,000,000 in FY2026.",
                    "text/plain",
                )
            },
        )
        r_md = await client.post(
            "/api/v1/rag/ingest",
            headers=headers_a,
            files={
                "file": (
                    "playbook.md",
                    b"# Operations\n\nDeployment uses a single slim container.",
                    "text/markdown",
                )
            },
        )
        r_pdf = await client.post(
            "/api/v1/rag/ingest",
            headers=headers_a,
            files={"file": ("filing.pdf", _make_pdf_bytes(), "application/pdf")},
        )
        assert r_txt.status_code == 201
        assert r_md.status_code == 201
        assert r_pdf.status_code == 201
        txt_doc_id = r_txt.json()["id"]
        collection = r_txt.json()["qdrant_collection"]

        # Verify Qdrant collection has mandatory KEYWORD payload indexes.
        qc = AsyncQdrantClient(
            url=os.environ.get("QDRANT_URL", "http://localhost:6333"),
            check_compatibility=False,
        )
        try:
            info = await qc.get_collection(collection)
            schema = info.payload_schema or {}
            assert "tenant_id" in schema
            assert "document_id" in schema
        finally:
            await qc.close()

        # 2. List documents shows all 3 ready rows for Tenant A and 0 for Tenant B.
        list_a = await client.get("/api/v1/rag/documents", headers=headers_a)
        assert list_a.status_code == 200
        assert len(list_a.json()["documents"]) == 3
        assert all(d["status"] == "ready" for d in list_a.json()["documents"])

        list_b = await client.get("/api/v1/rag/documents", headers=headers_b)
        assert list_b.status_code == 200
        assert list_b.json()["documents"] == []

        # 3. Query returns matching chunk for Tenant A and zero for Tenant B.
        q_a = await client.post(
            "/api/v1/rag/query",
            headers=headers_a,
            json={"query": "annual revenue FY2026", "top_k": 5},
        )
        assert q_a.status_code == 200
        assert any("88,000,000" in c["content"] for c in q_a.json()["chunks"])

        q_b = await client.post(
            "/api/v1/rag/query",
            headers=headers_b,
            json={"query": "annual revenue FY2026", "top_k": 5},
        )
        assert q_b.status_code == 200
        assert q_b.json()["chunks"] == []

        # 4. Tenant B delete of Tenant A's doc returns 404.
        del_b = await client.delete(
            f"/api/v1/rag/documents/{txt_doc_id}", headers=headers_b
        )
        assert del_b.status_code == 404

        # 5. Generate writes real finops_ledger row; upstream failure returns 503.
        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(
                return_value="Tenant Alpha annual revenue reached $88,000,000 in FY2026."
            ),
        ):
            gen_ok = await client.post(
                "/api/v1/rag/generate",
                headers=headers_a,
                json={"query": "What was Tenant Alpha annual revenue in FY2026?"},
            )
        assert gen_ok.status_code == 200

        async with get_db_session() as session:
            ledger = await FinOpsRepository(session).list_ledger_entries(tenant_a)
        assert any(row.source == "rag" for row in ledger)

        with patch(
            "app.rag.pipeline.call_upstream_llm",
            new=AsyncMock(return_value=None),
        ):
            gen_fail = await client.post(
                "/api/v1/rag/generate",
                headers=headers_a,
                json={"query": "What was Tenant Alpha annual revenue in FY2026?"},
            )
        assert gen_fail.status_code == 503

        # 6. Delete removes both Postgres row and Qdrant vectors.
        del_a = await client.delete(
            f"/api/v1/rag/documents/{txt_doc_id}", headers=headers_a
        )
        assert del_a.status_code == 200
        assert del_a.json()["deleted"] is True

        list_after = await client.get("/api/v1/rag/documents", headers=headers_a)
        assert all(d["id"] != txt_doc_id for d in list_after.json()["documents"])

        remaining = await default_dense_retriever.vector_store.search(
            query="88,000,000", tenant_id=tenant_a, top_k=5
        )
        assert all(c.metadata.get("document_id") != txt_doc_id for c in remaining)
