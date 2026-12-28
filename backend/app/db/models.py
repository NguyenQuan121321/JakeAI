"""Canonical JakeAI v1.0 SQLAlchemy ORM models (8 PostgreSQL 16 tables).

Schema strictly mirrors .agents/ai-orchestration-v1/SPEC_DATABASE_DESIGN.md:
- UUID primary keys generated in Python via uuid.uuid4()
- tenant_id VARCHAR(64) NOT NULL leading every composite index
- TIMESTAMPTZ UTC timestamps via UTCDateTime
- NUMERIC(14, 8) Decimal columns for all monetary values (never float)
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, JSONBType, UTCDateTime


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(UTC)


class BYOKKeyModel(Base):
    """Encrypted provider credentials bound via AES-256-GCM AAD."""

    __tablename__ = "byok_keys"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'revoked')", name="ck_byok_status"),
        UniqueConstraint("tenant_id", "provider", name="uq_byok_tenant_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    aad_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    key_last4: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class TenantBudgetModel(Base):
    """Authoritative monthly token and USD spend ceilings per tenant."""

    __tablename__ = "tenant_budgets"
    __table_args__ = (
        CheckConstraint(
            "monthly_token_limit >= 0", name="ck_tenant_budgets_token_limit"
        ),
        CheckConstraint("monthly_budget_usd >= 0", name="ck_tenant_budgets_budget_usd"),
        CheckConstraint(
            "soft_warn_pct BETWEEN 1 AND 100", name="ck_tenant_budgets_soft_warn_pct"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    monthly_token_limit: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=1_000_000, server_default=text("1000000")
    )
    monthly_budget_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8, asdecimal=True),
        nullable=False,
        default=Decimal("25.00000000"),
        server_default=text("25.00000000"),
    )
    soft_warn_pct: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=80, server_default=text("80")
    )
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class FinOpsLedgerModel(Base):
    """Immutable usage and cost ledger with tenant-scoped idempotency."""

    __tablename__ = "finops_ledger"
    __table_args__ = (
        CheckConstraint(
            "source IN ('chat', 'gateway', 'agent', 'rag', 'embedding')",
            name="ck_finops_source",
        ),
        CheckConstraint("input_tokens >= 0", name="ck_finops_input_tokens"),
        CheckConstraint("output_tokens >= 0", name="ck_finops_output_tokens"),
        CheckConstraint("cost_usd >= 0", name="ck_finops_cost_usd"),
        CheckConstraint("latency_ms >= 0", name="ck_finops_latency_ms"),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_finops_tenant_idem"),
        Index("idx_finops_tenant_created", "tenant_id", text("created_at DESC")),
        Index(
            "idx_finops_tenant_user_created",
            "tenant_id",
            "user_id",
            text("created_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8, asdecimal=True),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    latency_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class ConversationModel(Base):
    """Persistent AI workspace conversation threads."""

    __tablename__ = "conversations"
    __table_args__ = (
        Index(
            "idx_conv_tenant_user_updated",
            "tenant_id",
            "user_id",
            text("updated_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        default="New Conversation",
        server_default=text("'New Conversation'"),
    )
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class MessageModel(Base):
    """Messages within persistent AI workspace conversations."""

    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant', 'system')", name="ck_messages_role"
        ),
        Index(
            "idx_msg_tenant_conv_created",
            "tenant_id",
            "conversation_id",
            text("created_at ASC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations_json: Mapped[list[dict[str, Any]] | dict[str, Any] | None] = (
        mapped_column(JSONBType, nullable=True)
    )
    telemetry_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONBType, nullable=True
    )
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class AgentRunModel(Base):
    """Durable orchestrator execution records."""

    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_agent_runs_status",
        ),
        CheckConstraint("input_tokens >= 0", name="ck_agent_runs_input_tokens"),
        CheckConstraint("output_tokens >= 0", name="ck_agent_runs_output_tokens"),
        CheckConstraint("cost_usd >= 0", name="ck_agent_runs_cost_usd"),
        Index(
            "idx_runs_tenant_owner_created",
            "tenant_id",
            "owner_user_id",
            text("created_at DESC"),
        ),
        Index("idx_runs_tenant_task", "tenant_id", "task_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    final_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(14, 8, asdecimal=True),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class AgentRunStepModel(Base):
    """Redacted, size-bounded execution steps for an orchestrator run."""

    __tablename__ = "agent_run_steps"
    __table_args__ = (
        CheckConstraint("step_index >= 0", name="ck_agent_run_steps_index"),
        CheckConstraint(
            "kind IN ('llm', 'tool_call', 'verification', 'error')",
            name="ck_agent_run_steps_kind",
        ),
        CheckConstraint(
            "status IN ('started', 'completed', 'failed')",
            name="ck_agent_run_steps_status",
        ),
        CheckConstraint("duration_ms >= 0", name="ck_agent_run_steps_duration"),
        Index(
            "idx_steps_tenant_run_index",
            "tenant_id",
            "run_id",
            text("step_index ASC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_index: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    tool_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    args_json: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    result_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    duration_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class RAGDocumentModel(Base):
    """Knowledge base document catalog with dual-write lifecycle status."""

    __tablename__ = "rag_documents"
    __table_args__ = (
        CheckConstraint("byte_size > 0", name="ck_rag_docs_byte_size"),
        CheckConstraint("chunk_count >= 0", name="ck_rag_docs_chunk_count"),
        CheckConstraint("embedding_dim > 0", name="ck_rag_docs_embedding_dim"),
        CheckConstraint(
            "status IN ('processing', 'ready', 'failed', 'deleting')",
            name="ck_rag_docs_status",
        ),
        Index("idx_rag_docs_tenant_created", "tenant_id", text("created_at DESC")),
        Index("idx_rag_docs_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    embedding_model: Mapped[str] = mapped_column(String(100), nullable=False)
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False)
    qdrant_collection: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
