"""Repository for conversations and messages tables."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select

from app.db.models import ConversationModel, MessageModel

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class ConversationRepository:
    """Tenant- and owner-scoped SQL persistence for chat threads and messages."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_conversation(
        self,
        tenant_id: str,
        *,
        user_id: str,
        title: str = "New Conversation",
        model: str | None = None,
        conversation_id: uuid.UUID | None = None,
    ) -> ConversationModel:
        """Create a new conversation row for (tenant_id, user_id)."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        now = datetime.now(UTC)
        row = ConversationModel(
            id=conversation_id or uuid.uuid4(),
            tenant_id=tenant_id,
            user_id=user_id,
            title=title[:200],
            model=model[:128] if model else None,
            created_at=now,
            updated_at=now,
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def get_conversation(
        self, tenant_id: str, conversation_id: uuid.UUID, *, user_id: str | None = None
    ) -> ConversationModel | None:
        """Fetch a conversation strictly scoped by tenant_id (and optionally user_id)."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(ConversationModel).where(
            ConversationModel.tenant_id == tenant_id,
            ConversationModel.id == conversation_id,
        )
        if user_id is not None:
            stmt = stmt.where(ConversationModel.user_id == user_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_conversations(
        self,
        tenant_id: str,
        *,
        user_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationModel]:
        """List conversations for (tenant_id, user_id) ordered by updated_at DESC."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = (
            select(ConversationModel)
            .where(
                ConversationModel.tenant_id == tenant_id,
                ConversationModel.user_id == user_id,
            )
            .order_by(ConversationModel.updated_at.desc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 200)))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def add_message(
        self,
        tenant_id: str,
        *,
        conversation_id: uuid.UUID,
        role: str,
        content: str,
        citations_json: list[dict[str, Any]] | dict[str, Any] | None = None,
        telemetry_json: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> MessageModel:
        """Append a message to a conversation owned by tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        conv = await self.get_conversation(tenant_id, conversation_id)
        if conv is None:
            raise LookupError("Conversation not found for tenant")
        now = datetime.now(UTC)
        msg = MessageModel(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            tenant_id=tenant_id,
            role=role,
            content=content,
            citations_json=citations_json,
            telemetry_json=telemetry_json,
            request_id=request_id[:64] if request_id else None,
            created_at=now,
        )
        conv.updated_at = now
        self.session.add(msg)
        await self.session.commit()
        await self.session.refresh(msg)
        return msg

    async def list_messages(
        self,
        tenant_id: str,
        *,
        conversation_id: uuid.UUID,
        limit: int = 200,
    ) -> list[MessageModel]:
        """List messages for a tenant-scoped conversation ordered chronologically."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = (
            select(MessageModel)
            .where(
                MessageModel.tenant_id == tenant_id,
                MessageModel.conversation_id == conversation_id,
            )
            .order_by(MessageModel.created_at.asc())
            .limit(max(1, min(limit, 500)))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def delete_conversation(
        self,
        tenant_id: str,
        conversation_id: uuid.UUID,
        *,
        user_id: str | None = None,
    ) -> bool:
        """Delete a conversation (cascading messages) scoped by tenant_id/user_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = delete(ConversationModel).where(
            ConversationModel.tenant_id == tenant_id,
            ConversationModel.id == conversation_id,
        )
        if user_id is not None:
            stmt = stmt.where(ConversationModel.user_id == user_id)
        result: Any = await self.session.execute(stmt)
        await self.session.commit()
        return int(result.rowcount or 0) == 1
