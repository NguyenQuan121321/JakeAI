"""Lean single-container RAG HTTP endpoints backed by Qdrant and PostgreSQL."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime  # noqa: TC003
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import UploadFile

from app.core.context import TenantContext  # noqa: TC001
from app.core.rate_limiter import enforce_rate_limit, rate_limit_dependency
from app.core.security import get_current_tenant
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.repositories.rag_document_repo import RAGDocumentRepository
from app.db.session import get_db_session
from app.finops.budget import get_budget_manager
from app.finops.pricing import calculate_baseline_cost
from app.optimizer.token_pruner import estimate_tokens
from app.rag.context_selector import get_context_selector
from app.rag.embedding import EmbeddingServiceError
from app.rag.ingestion import (
    DocumentIngestRequest,
    DocumentIngestResponse,
    default_ingestion_pipeline,
)
from app.rag.models import AbstentionReason, Citation, DocumentChunk
from app.rag.parsers import (
    ALLOWED_UPLOAD_EXTENSIONS,
    MAX_UPLOAD_BYTES,
    UnsupportedDocumentTypeError,
    sanitize_filename,
)
from app.rag.pipeline import default_rag_pipeline
from app.rag.retriever import default_dense_retriever
from app.rag.vector_store import VectorStoreUnavailableError

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(rate_limit_dependency)])

_ALLOWED_UPLOAD_MIMES: frozenset[str] = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/x-markdown",
        "application/pdf",
        "application/x-pdf",
        "application/octet-stream",
    }
)


class RAGDocumentItem(BaseModel):
    """Tenant-scoped RAG document catalog entry."""

    id: str
    filename: str
    content_type: str
    byte_size: int
    chunk_count: int
    embedding_model: str
    embedding_dim: int
    qdrant_collection: str
    status: str
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class RAGDocumentListResponse(BaseModel):
    """Paginated list of tenant RAG documents."""

    tenant_id: str
    documents: list[RAGDocumentItem]
    total: int


class RAGDocumentDeleteResponse(BaseModel):
    """Result of deleting a RAG document from Qdrant and PostgreSQL."""

    id: str
    tenant_id: str
    deleted: bool


class RAGQueryRequest(BaseModel):
    """Payload to search tenant RAG index."""

    query: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Query text to retrieve relevant chunks",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Maximum number of chunks to return",
    )
    select_context: bool = Field(
        default=False,
        description="Whether to apply context selection, deduplication, and budget packing",
    )
    max_context_tokens: int = Field(
        default=800,
        ge=100,
        le=4000,
        description="Maximum context tokens ceiling for selection",
    )


class RAGQueryResponse(BaseModel):
    """Response returning retrieved document chunks and latency."""

    query: str
    tenant_id: str
    chunks: list[DocumentChunk]
    latency_ms: float
    total_candidates: int
    selected_context: str | None = Field(
        default=None,
        description="Structured context string with citation markers if select_context=True",
    )
    context_tokens: int | None = Field(
        default=None,
        description="Tokens in selected context",
    )
    tokens_saved: int | None = Field(
        default=None,
        description="Tokens eliminated through relevance filtering and redundancy pruning",
    )
    reduction_ratio: float | None = Field(
        default=None,
        description="Token reduction ratio: tokens_saved / raw_candidate_tokens",
    )


class RAGGenerateRequest(BaseModel):
    """Payload for grounded RAG generation."""

    query: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Query or question to answer using grounded tenant context",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Number of candidate chunks to retrieve",
    )
    max_context_tokens: int = Field(
        default=800,
        ge=100,
        le=4000,
        description="Maximum tokens allocated for selected context",
    )
    model: str | None = Field(
        default=None,
        description="Optional provider model override",
    )


class RAGGenerateResponse(BaseModel):
    """Outcome of grounded RAG generation."""

    query: str
    tenant_id: str
    answer: str
    citations: list[Citation] = Field(default_factory=list)
    context_tokens: int
    tokens_saved: int
    reduction_ratio: float
    latency_ms: float
    status: str = Field(
        default="SUCCESS", description="Pipeline status: SUCCESS or ABSTAINED"
    )
    abstention_reason: str | None = Field(
        default=None, description="Abstention reason code if applicable"
    )
    grounding: Any | None = Field(
        default=None, description="Claim-level grounding and verification breakdown"
    )
    envelope_tokens: int | None = Field(
        default=None,
        description="Exact serialized token count of canonical 6-stage context envelope",
    )


def _parse_bounded_int(
    raw: Any, *, field_name: str, default: int, lo: int, hi: int
) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid integer for '{field_name}'.",
        ) from None
    if value < lo or value > hi:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'{field_name}' must be between {lo} and {hi}.",
        )
    return value


@router.post(
    "/ingest",
    response_model=DocumentIngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest document into tenant RAG index",
    description=(
        "Accepts either a multipart/form-data file upload (.txt, .md, .pdf up to 10 MB) "
        "or an application/json text payload. Chunks, embeds via API embeddings, upserts "
        "into Qdrant, and records lifecycle state in rag_documents."
    ),
    responses={
        422: {
            "description": "Validation Error",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/HTTPValidationError"}
                }
            },
        }
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/DocumentIngestRequest"}
                },
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "title": {"type": "string"},
                            "chunk_size": {
                                "type": "integer",
                                "default": 500,
                                "minimum": 50,
                                "maximum": 4000,
                            },
                            "chunk_overlap": {
                                "type": "integer",
                                "default": 50,
                                "minimum": 0,
                                "maximum": 1000,
                            },
                        },
                    }
                },
            },
        }
    },
)
async def ingest_document(
    http_request: Request,
    tenant_ctx: TenantContext = Depends(get_current_tenant),
) -> DocumentIngestResponse:
    """Ingest a multipart uploaded file or JSON text payload into Qdrant and SQL."""
    content_type_header = http_request.headers.get("content-type", "").lower()

    try:
        if content_type_header.startswith("multipart/form-data"):
            form = await http_request.form()
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Multipart field 'file' is required.",
                )
            raw_filename = form.get("title") or upload.filename or "document.txt"
            original_name = upload.filename or str(raw_filename)
            safe_name = sanitize_filename(original_name, default="document.txt")
            ext = Path(safe_name).suffix.lower()
            if ext not in ALLOWED_UPLOAD_EXTENSIONS:
                raise UnsupportedDocumentTypeError(
                    f"Unsupported document format for file '{safe_name}'. "
                    f"Allowed extensions: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}."
                )

            upload_mime = (upload.content_type or "").split(";", 1)[0].strip().lower()
            if upload_mime and upload_mime not in _ALLOWED_UPLOAD_MIMES:
                raise UnsupportedDocumentTypeError(
                    f"Unsupported MIME type '{upload_mime}' for file '{safe_name}'."
                )

            data = await upload.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=f"Uploaded file exceeds maximum size of {MAX_UPLOAD_BYTES} bytes.",
                )
            if len(data) == 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Uploaded file is empty.",
                )

            chunk_size = _parse_bounded_int(
                form.get("chunk_size"),
                field_name="chunk_size",
                default=500,
                lo=50,
                hi=4000,
            )
            chunk_overlap = _parse_bounded_int(
                form.get("chunk_overlap"),
                field_name="chunk_overlap",
                default=50,
                lo=0,
                hi=1000,
            )
            title_override = form.get("title")
            meta: dict[str, Any] = {}
            if title_override and str(title_override).strip():
                meta["title"] = str(title_override).strip()[:200]

            return await default_ingestion_pipeline.ingest_file_bytes(
                data=data,
                filename=safe_name,
                tenant_id=tenant_ctx.tenant_id,
                mime_type=upload_mime or None,
                metadata=meta,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                created_by=tenant_ctx.user_id,
                require_pdf_magic=(ext == ".pdf"),
            )

        raw_body = await http_request.body()
        if len(raw_body) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Request body exceeds maximum size of {MAX_UPLOAD_BYTES} bytes.",
            )
        try:
            payload = json.loads(raw_body) if raw_body else {}
        except ValueError:
            raise RequestValidationError(
                [
                    {
                        "loc": ("body",),
                        "msg": "Invalid JSON body.",
                        "type": "json_invalid",
                    }
                ]
            ) from None

        try:
            ingest_req = DocumentIngestRequest.model_validate(payload)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from None

        return await default_ingestion_pipeline.ingest(
            request=ingest_req,
            tenant_id=tenant_ctx.tenant_id,
            created_by=tenant_ctx.user_id,
        )
    except (UnsupportedDocumentTypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except (VectorStoreUnavailableError, EmbeddingServiceError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/documents",
    response_model=RAGDocumentListResponse,
    status_code=status.HTTP_200_OK,
    summary="List tenant RAG documents",
    description="List all indexed RAG documents for the authenticated tenant, excluding deleting items.",
)
async def list_documents(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    tenant_ctx: TenantContext = Depends(get_current_tenant),
) -> RAGDocumentListResponse:
    """List tenant-scoped RAG document metadata ordered newest first."""
    async with get_db_session() as session:
        rows = await RAGDocumentRepository(session).list_documents(
            tenant_ctx.tenant_id,
            include_deleting=False,
            limit=limit,
            offset=offset,
        )
    items = [
        RAGDocumentItem(
            id=str(row.id),
            filename=row.filename,
            content_type=row.content_type,
            byte_size=row.byte_size,
            chunk_count=row.chunk_count,
            embedding_model=row.embedding_model,
            embedding_dim=row.embedding_dim,
            qdrant_collection=row.qdrant_collection,
            status=row.status,
            error_message=row.error_message,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
        for row in rows
    ]
    return RAGDocumentListResponse(
        tenant_id=tenant_ctx.tenant_id,
        documents=items,
        total=len(items),
    )


@router.delete(
    "/documents/{doc_id}",
    response_model=RAGDocumentDeleteResponse,
    status_code=status.HTTP_200_OK,
    summary="Delete a tenant RAG document",
    description="Marks document deleting, deletes Qdrant vectors scoped by tenant_id and document_id, then deletes SQL metadata.",
)
async def delete_document(
    doc_id: str,
    tenant_ctx: TenantContext = Depends(get_current_tenant),
) -> RAGDocumentDeleteResponse:
    """Delete a tenant-scoped RAG document from Qdrant and PostgreSQL."""
    try:
        doc_uuid = uuid.UUID(doc_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        ) from None

    async with get_db_session() as session:
        repo = RAGDocumentRepository(session)
        row = await repo.get_document(tenant_ctx.tenant_id, doc_uuid)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document not found.",
            )
        target_collection = row.qdrant_collection
        await repo.update_status(
            tenant_ctx.tenant_id,
            doc_uuid,
            status="deleting",
        )

    try:
        await default_dense_retriever.delete_document(
            tenant_id=tenant_ctx.tenant_id,
            document_id=str(doc_uuid),
            collection_name=target_collection,
        )
    except Exception as exc:
        async with get_db_session() as session:
            await RAGDocumentRepository(session).update_status(
                tenant_ctx.tenant_id,
                doc_uuid,
                status="deleting",
                error_message=str(exc),
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to delete document vectors from Qdrant; document retained in deleting state for retry.",
        ) from exc

    async with get_db_session() as session:
        await RAGDocumentRepository(session).delete_document(
            tenant_ctx.tenant_id, doc_uuid
        )

    return RAGDocumentDeleteResponse(
        id=str(doc_uuid),
        tenant_id=tenant_ctx.tenant_id,
        deleted=True,
    )


@router.post(
    "/query",
    response_model=RAGQueryResponse,
    status_code=status.HTTP_200_OK,
    summary="Query tenant-isolated RAG index",
    description="Retrieve relevant document chunks using tenant-isolated dense Qdrant vector search.",
)
async def query_documents(
    request: RAGQueryRequest,
    tenant_ctx: TenantContext = Depends(get_current_tenant),
) -> RAGQueryResponse:
    """Retrieve indexed document chunks for tenant with optional context selection."""
    try:
        retrieval_res = await default_dense_retriever.retrieve(
            query=request.query,
            tenant_id=tenant_ctx.tenant_id,
            top_k=request.top_k,
        )
    except (VectorStoreUnavailableError, EmbeddingServiceError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    if not request.select_context:
        return RAGQueryResponse(
            query=retrieval_res.query,
            tenant_id=tenant_ctx.tenant_id,
            chunks=retrieval_res.chunks,
            latency_ms=retrieval_res.latency_ms,
            total_candidates=retrieval_res.total_candidates,
        )

    context_selector = get_context_selector()
    context_res = context_selector.select_context(
        candidates=retrieval_res.chunks,
        query=request.query,
        tenant_id=tenant_ctx.tenant_id,
        max_tokens=request.max_context_tokens,
    )

    return RAGQueryResponse(
        query=retrieval_res.query,
        tenant_id=tenant_ctx.tenant_id,
        chunks=context_res.selected_chunks,
        latency_ms=retrieval_res.latency_ms,
        total_candidates=retrieval_res.total_candidates,
        selected_context=context_res.formatted_context,
        context_tokens=context_res.selected_tokens,
        tokens_saved=context_res.tokens_saved,
        reduction_ratio=context_res.reduction_ratio,
    )


@router.post(
    "/generate",
    response_model=RAGGenerateResponse,
    status_code=status.HTTP_200_OK,
    summary="Generate grounded answer via dense RAG pipeline",
    description="Execute dense Qdrant search, context packing, rate limiting, FinOps accounting, grounded synthesis, and citation mapping.",
)
async def generate_rag_answer(
    request: RAGGenerateRequest,
    http_request: Request,
    tenant_ctx: TenantContext = Depends(get_current_tenant),
) -> RAGGenerateResponse:
    """Execute grounded RAG generation with FinOps reservation and ledger settlement."""
    await enforce_rate_limit(http_request, tenant_ctx.tenant_id)

    request_id = (
        getattr(http_request.state, "correlation_id", None)
        or f"rag-{uuid.uuid4().hex[:12]}"
    )
    target_model = request.model or "gemini-1.5-flash"
    est_input = int(estimate_tokens(request.query)) + request.max_context_tokens
    est_output = 512
    est_cost = calculate_baseline_cost(
        model=target_model,
        raw_input_tokens=est_input,
        output_tokens=est_output,
    )

    budget_mgr = get_budget_manager()
    reservation, deny_msg = await budget_mgr.reserve_budget(
        tenant_ctx.tenant_id,
        estimated_tokens=est_input + est_output,
        estimated_cost_usd=est_cost,
    )
    if reservation is None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=deny_msg or "Token budget quota exceeded",
        )

    settled = False
    try:
        gen_result = await default_rag_pipeline.generate_grounded_answer(
            query=request.query,
            tenant_id=tenant_ctx.tenant_id,
            max_context_tokens=request.max_context_tokens,
            top_k=request.top_k,
            model=request.model,
            correlation_id=request_id,
        )

        if gen_result.abstention_reason in (
            AbstentionReason.PROVIDER_FAILURE,
            AbstentionReason.RETRIEVAL_FAILURE,
        ):
            await budget_mgr.finalize_reservation(reservation, 0, 0.0)
            settled = True
            detail = (
                "Upstream LLM provider is unavailable for RAG generation."
                if gen_result.abstention_reason == AbstentionReason.PROVIDER_FAILURE
                else "RAG retrieval infrastructure is currently unavailable."
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=detail,
            )

        usage = gen_result.usage or {}
        in_tokens = int(usage.get("input_tokens", 0) or 0)
        out_tokens = int(usage.get("output_tokens", 0) or 0)
        cost_usd = Decimal(str(usage.get("cost_usd", Decimal("0")) or 0)).quantize(
            Decimal("0.00000001")
        )
        total_tokens = in_tokens + out_tokens

        await budget_mgr.finalize_reservation(
            reservation,
            total_tokens,
            float(cost_usd),
        )
        settled = True

        if total_tokens > 0 or cost_usd > 0:
            async with get_db_session() as session:
                await FinOpsRepository(session).insert_ledger_entry(
                    tenant_ctx.tenant_id,
                    user_id=tenant_ctx.user_id,
                    idempotency_key=f"rag:{request_id}",
                    provider=str(usage.get("provider") or "gemini"),
                    model=str(usage.get("model") or target_model),
                    source="rag",
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    cost_usd=cost_usd,
                    latency_ms=round(gen_result.latency_ms),
                    request_id=request_id,
                )

        return RAGGenerateResponse(
            query=gen_result.query,
            tenant_id=gen_result.tenant_id,
            answer=gen_result.answer,
            citations=gen_result.citations,
            context_tokens=gen_result.context_selection.selected_tokens,
            tokens_saved=gen_result.context_selection.tokens_saved,
            reduction_ratio=gen_result.context_selection.reduction_ratio,
            latency_ms=gen_result.latency_ms,
            status=gen_result.status,
            abstention_reason=str(gen_result.abstention_reason)
            if gen_result.abstention_reason
            else None,
            grounding=gen_result.grounding,
            envelope_tokens=getattr(gen_result.context_envelope, "total_tokens", None)
            if getattr(gen_result, "context_envelope", None)
            else gen_result.context_selection.selected_tokens,
        )
    finally:
        if not settled:
            try:
                await budget_mgr.finalize_reservation(reservation, 0, 0.0)
            except Exception as refund_exc:
                logger.debug(
                    "Failed to refund RAG budget reservation: %s",
                    type(refund_exc).__name__,
                )
