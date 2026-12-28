"""Initial JakeAI v1.0 schema with all 8 canonical PostgreSQL 16 tables.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-29 00:00:00+00:00
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONB = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    """Create all 8 canonical JakeAI v1.0 tables, constraints, and indexes."""
    # 1. byok_keys
    op.create_table(
        "byok_keys",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("key_id", sa.String(length=64), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column(
            "aad_revision",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("key_last4", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('active', 'revoked')", name="ck_byok_status"),
        sa.UniqueConstraint("tenant_id", "provider", name="uq_byok_tenant_provider"),
    )

    # 2. tenant_budgets
    op.create_table(
        "tenant_budgets",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False, unique=True),
        sa.Column(
            "monthly_token_limit",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("1000000"),
        ),
        sa.Column(
            "monthly_budget_usd",
            sa.Numeric(precision=14, scale=8, asdecimal=True),
            nullable=False,
            server_default=sa.text("25.00000000"),
        ),
        sa.Column(
            "soft_warn_pct",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("80"),
        ),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "monthly_token_limit >= 0", name="ck_tenant_budgets_token_limit"
        ),
        sa.CheckConstraint(
            "monthly_budget_usd >= 0", name="ck_tenant_budgets_budget_usd"
        ),
        sa.CheckConstraint(
            "soft_warn_pct BETWEEN 1 AND 100",
            name="ck_tenant_budgets_soft_warn_pct",
        ),
    )

    # 3. finops_ledger
    op.create_table(
        "finops_ledger",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("conversation_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=14, scale=8, asdecimal=True),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "latency_ms",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "source IN ('chat', 'gateway', 'agent', 'rag', 'embedding')",
            name="ck_finops_source",
        ),
        sa.CheckConstraint("input_tokens >= 0", name="ck_finops_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_finops_output_tokens"),
        sa.CheckConstraint("cost_usd >= 0", name="ck_finops_cost_usd"),
        sa.CheckConstraint("latency_ms >= 0", name="ck_finops_latency_ms"),
        sa.UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_finops_tenant_idem"
        ),
    )
    op.create_index(
        "idx_finops_tenant_created",
        "finops_ledger",
        ["tenant_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "idx_finops_tenant_user_created",
        "finops_ledger",
        ["tenant_id", "user_id", sa.text("created_at DESC")],
    )

    # 4. conversations
    op.create_table(
        "conversations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column(
            "title",
            sa.String(length=200),
            nullable=False,
            server_default=sa.text("'New Conversation'"),
        ),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )
    op.create_index(
        "idx_conv_tenant_user_updated",
        "conversations",
        ["tenant_id", "user_id", sa.text("updated_at DESC")],
    )

    # 5. messages
    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "conversation_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("citations_json", _JSONB, nullable=True),
        sa.Column("telemetry_json", _JSONB, nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "role IN ('user', 'assistant', 'system')", name="ck_messages_role"
        ),
    )
    op.create_index(
        "idx_msg_tenant_conv_created",
        "messages",
        ["tenant_id", "conversation_id", sa.text("created_at ASC")],
    )

    # 6. agent_runs
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("task_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("final_output", sa.Text(), nullable=True),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=14, scale=8, asdecimal=True),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column(
            "cancel_requested",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_agent_runs_status",
        ),
        sa.CheckConstraint("input_tokens >= 0", name="ck_agent_runs_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_agent_runs_output_tokens"),
        sa.CheckConstraint("cost_usd >= 0", name="ck_agent_runs_cost_usd"),
    )
    op.create_index(
        "idx_runs_tenant_owner_created",
        "agent_runs",
        ["tenant_id", "owner_user_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "idx_runs_tenant_task",
        "agent_runs",
        ["tenant_id", "task_id"],
    )

    # 7. agent_run_steps
    op.create_table(
        "agent_run_steps",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "run_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=True),
        sa.Column("args_json", _JSONB, nullable=True),
        sa.Column("result_preview", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "duration_ms",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint("step_index >= 0", name="ck_agent_run_steps_index"),
        sa.CheckConstraint(
            "kind IN ('llm', 'tool_call', 'verification', 'error')",
            name="ck_agent_run_steps_kind",
        ),
        sa.CheckConstraint(
            "status IN ('started', 'completed', 'failed')",
            name="ck_agent_run_steps_status",
        ),
        sa.CheckConstraint("duration_ms >= 0", name="ck_agent_run_steps_duration"),
    )
    op.create_index(
        "idx_steps_tenant_run_index",
        "agent_run_steps",
        ["tenant_id", "run_id", sa.text("step_index ASC")],
    )

    # 8. rag_documents
    op.create_table(
        "rag_documents",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column(
            "chunk_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("embedding_model", sa.String(length=100), nullable=False),
        sa.Column("embedding_dim", sa.Integer(), nullable=False),
        sa.Column("qdrant_collection", sa.String(length=100), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint("byte_size > 0", name="ck_rag_docs_byte_size"),
        sa.CheckConstraint("chunk_count >= 0", name="ck_rag_docs_chunk_count"),
        sa.CheckConstraint("embedding_dim > 0", name="ck_rag_docs_embedding_dim"),
        sa.CheckConstraint(
            "status IN ('processing', 'ready', 'failed', 'deleting')",
            name="ck_rag_docs_status",
        ),
    )
    op.create_index(
        "idx_rag_docs_tenant_created",
        "rag_documents",
        ["tenant_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "idx_rag_docs_tenant_status",
        "rag_documents",
        ["tenant_id", "status"],
    )


def downgrade() -> None:
    """Drop all indexes and canonical tables in reverse dependency order."""
    op.drop_index("idx_rag_docs_tenant_status", table_name="rag_documents")
    op.drop_index("idx_rag_docs_tenant_created", table_name="rag_documents")
    op.drop_table("rag_documents")

    op.drop_index("idx_steps_tenant_run_index", table_name="agent_run_steps")
    op.drop_table("agent_run_steps")

    op.drop_index("idx_runs_tenant_task", table_name="agent_runs")
    op.drop_index("idx_runs_tenant_owner_created", table_name="agent_runs")
    op.drop_table("agent_runs")

    op.drop_index("idx_msg_tenant_conv_created", table_name="messages")
    op.drop_table("messages")

    op.drop_index("idx_conv_tenant_user_updated", table_name="conversations")
    op.drop_table("conversations")

    op.drop_index("idx_finops_tenant_user_created", table_name="finops_ledger")
    op.drop_index("idx_finops_tenant_created", table_name="finops_ledger")
    op.drop_table("finops_ledger")

    op.drop_table("tenant_budgets")
    op.drop_table("byok_keys")
