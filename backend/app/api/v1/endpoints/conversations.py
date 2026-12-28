"""Persistent AI Workspace conversation endpoints backed by PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.rate_limiter import rate_limit_dependency
from app.core.security import get_current_tenant
from app.db.repositories.conversation_repo import ConversationRepository
from app.db.session import get_db_session

if TYPE_CHECKING:
    from app.core.context import TenantContext

router = APIRouter(dependencies=[Depends(rate_limit_dependency)])


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_uuid_or_404(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        ) from None


class ConversationItem(BaseModel):
    """Public summary of one persistent conversation thread."""

    id: str
    tenant_id: str
    user_id: str
    title: str
    model: str | None = None
    created_at: str
    updated_at: str


class ConversationListResponse(BaseModel):
    """Paginated list of conversations owned by the authenticated user."""

    items: list[ConversationItem] = Field(default_factory=list)
    limit: int = 50
    offset: int = 0


class MessageItem(BaseModel):
    """Public DTO for one persisted conversation message."""

    id: str
    conversation_id: str
    role: str
    content: str
    citations_json: list[dict[str, Any]] | dict[str, Any] | None = None
    telemetry_json: dict[str, Any] | None = None
    request_id: str | None = None
    created_at: str


class ConversationMessagesResponse(BaseModel):
    """Chronological messages for an owned conversation thread."""

    conversation_id: str
    items: list[MessageItem] = Field(default_factory=list)


class DeleteConversationResponse(BaseModel):
    """Confirmation payload after deleting an owned conversation."""

    status: str = "deleted"
    conversation_id: str


@router.get("", response_model=ConversationListResponse)
async def list_conversations(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    context: TenantContext = Depends(get_current_tenant),
) -> ConversationListResponse:
    """List conversations owned by the calling user ordered by updated_at DESC."""
    async with get_db_session() as session:
        repo = ConversationRepository(session)
        rows = await repo.list_conversations(
            context.tenant_id,
            user_id=context.user_id,
            limit=limit,
            offset=offset,
        )
    return ConversationListResponse(
        items=[
            ConversationItem(
                id=str(row.id),
                tenant_id=row.tenant_id,
                user_id=row.user_id,
                title=row.title,
                model=row.model,
                created_at=_iso_utc(row.created_at),
                updated_at=_iso_utc(row.updated_at),
            )
            for row in rows
        ],
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{conversation_id}/messages",
    response_model=ConversationMessagesResponse,
)
async def get_conversation_messages(
    conversation_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    context: TenantContext = Depends(get_current_tenant),
) -> ConversationMessagesResponse:
    """Load chronological messages for an owned conversation thread."""
    conv_uuid = _parse_uuid_or_404(conversation_id)
    async with get_db_session() as session:
        repo = ConversationRepository(session)
        conv = await repo.get_conversation(
            context.tenant_id, conv_uuid, user_id=context.user_id
        )
        if conv is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not found",
            )
        rows = await repo.list_messages(
            context.tenant_id, conversation_id=conv_uuid, limit=limit
        )
    return ConversationMessagesResponse(
        conversation_id=str(conv_uuid),
        items=[
            MessageItem(
                id=str(row.id),
                conversation_id=str(row.conversation_id),
                role=row.role,
                content=row.content,
                citations_json=row.citations_json,
                telemetry_json=row.telemetry_json,
                request_id=row.request_id,
                created_at=_iso_utc(row.created_at),
            )
            for row in rows
        ],
    )


@router.delete(
    "/{conversation_id}",
    response_model=DeleteConversationResponse,
)
async def delete_conversation(
    conversation_id: str,
    context: TenantContext = Depends(get_current_tenant),
) -> DeleteConversationResponse:
    """Delete an owned conversation thread (cascading messages)."""
    conv_uuid = _parse_uuid_or_404(conversation_id)
    async with get_db_session() as session:
        repo = ConversationRepository(session)
        deleted = await repo.delete_conversation(
            context.tenant_id, conv_uuid, user_id=context.user_id
        )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )
    return DeleteConversationResponse(
        status="deleted",
        conversation_id=str(conv_uuid),
    )
