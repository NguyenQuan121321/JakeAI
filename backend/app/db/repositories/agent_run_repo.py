"""Repository for agent_runs and agent_run_steps tables with secret redaction."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select, update

from app.db.models import AgentRunModel, AgentRunStepModel

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_SENSITIVE_KEY_FRAGMENTS = ("authorization", "token", "secret", "password", "api_key")
_MAX_ARGS_BYTES = 4096
_MAX_PREVIEW_CHARS = 2048


def _redact_mapping(value: Any) -> Any:
    """Recursively redact sensitive fields before persisting step diagnostics."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if any(frag in key_lower for frag in _SENSITIVE_KEY_FRAGMENTS):
                cleaned[str(k)] = "[REDACTED]"
            else:
                cleaned[str(k)] = _redact_mapping(v)
        return cleaned
    if isinstance(value, list):
        return [_redact_mapping(item) for item in value]
    return value


def _bound_args_json(args_json: dict[str, Any] | None) -> dict[str, Any] | None:
    """Redact and enforce <= 4 KB JSON cap on step args_json."""
    if args_json is None:
        return None
    sanitized = _redact_mapping(args_json)
    serialized = json.dumps(sanitized, separators=(",", ":"), default=str)
    if len(serialized.encode("utf-8")) <= _MAX_ARGS_BYTES:
        return dict(sanitized)
    return {
        "_truncated": True,
        "preview": serialized[: _MAX_ARGS_BYTES - 128],
    }


def _bound_result_preview(result_preview: str | None) -> str | None:
    """Enforce <= 2 KB cap on step result_preview."""
    if result_preview is None:
        return None
    if len(result_preview) <= _MAX_PREVIEW_CHARS:
        return result_preview
    return result_preview[: _MAX_PREVIEW_CHARS - 16] + "...[truncated]"


class AgentRunRepository:
    """Tenant-scoped SQL persistence for durable orchestrator runs and steps."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_run(
        self,
        tenant_id: str,
        *,
        task_id: uuid.UUID,
        owner_user_id: str,
        title: str,
        prompt: str,
        model: str | None = None,
        status: str = "pending",
        conversation_id: uuid.UUID | None = None,
        request_id: str | None = None,
        run_id: uuid.UUID | None = None,
    ) -> AgentRunModel:
        """Persist a new orchestrator run row."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        row = AgentRunModel(
            id=run_id or uuid.uuid4(),
            task_id=task_id,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            conversation_id=conversation_id,
            title=title[:200],
            prompt=prompt,
            model=model[:128] if model else None,
            status=status,
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal("0"),
            cancel_requested=False,
            request_id=request_id[:64] if request_id else None,
            created_at=datetime.now(UTC),
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def get_run(self, tenant_id: str, run_id: uuid.UUID) -> AgentRunModel | None:
        """Fetch an agent run strictly scoped by tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(AgentRunModel).where(
            AgentRunModel.tenant_id == tenant_id,
            AgentRunModel.id == run_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_run_for_owner(
        self,
        tenant_id: str,
        run_id: uuid.UUID,
        *,
        owner_user_id: str,
        task_id: uuid.UUID | None = None,
    ) -> AgentRunModel | None:
        """Fetch a run strictly scoped by tenant_id, owner_user_id, and optional task_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(AgentRunModel).where(
            AgentRunModel.tenant_id == tenant_id,
            AgentRunModel.owner_user_id == owner_user_id,
            AgentRunModel.id == run_id,
        )
        if task_id is not None:
            stmt = stmt.where(AgentRunModel.task_id == task_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_runs_by_task(
        self,
        tenant_id: str,
        *,
        task_id: uuid.UUID,
        owner_user_id: str | None = None,
    ) -> list[AgentRunModel]:
        """List runs belonging to a task_id ordered newest-first."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(AgentRunModel).where(
            AgentRunModel.tenant_id == tenant_id,
            AgentRunModel.task_id == task_id,
        )
        if owner_user_id is not None:
            stmt = stmt.where(AgentRunModel.owner_user_id == owner_user_id)
        stmt = stmt.order_by(AgentRunModel.created_at.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def is_cancel_requested(self, tenant_id: str, run_id: uuid.UUID) -> bool:
        """Return True when cooperative cancellation has been requested for run_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(AgentRunModel.cancel_requested).where(
            AgentRunModel.tenant_id == tenant_id,
            AgentRunModel.id == run_id,
        )
        result = await self.session.execute(stmt)
        val = result.scalar_one_or_none()
        return bool(val)

    async def list_runs(
        self,
        tenant_id: str,
        *,
        owner_user_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AgentRunModel]:
        """List agent runs for tenant_id ordered newest-first."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(AgentRunModel).where(AgentRunModel.tenant_id == tenant_id)
        if owner_user_id is not None:
            stmt = stmt.where(AgentRunModel.owner_user_id == owner_user_id)
        if status is not None:
            stmt = stmt.where(AgentRunModel.status == status)
        stmt = (
            stmt.order_by(AgentRunModel.created_at.desc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 200)))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_run(
        self,
        tenant_id: str,
        run_id: uuid.UUID,
        *,
        status: str | None = None,
        final_output: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: Decimal | None = None,
        error_message: str | None = None,
        cancel_requested: bool | None = None,
        completed_at: datetime | None = None,
    ) -> AgentRunModel | None:
        """Atomically update an existing tenant-scoped agent run."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        values: dict[str, Any] = {}
        if status is not None:
            values["status"] = status
        if final_output is not None:
            values["final_output"] = final_output
        if input_tokens is not None:
            values["input_tokens"] = max(0, int(input_tokens))
        if output_tokens is not None:
            values["output_tokens"] = max(0, int(output_tokens))
        if cost_usd is not None:
            values["cost_usd"] = max(Decimal("0"), cost_usd)
        if error_message is not None:
            values["error_message"] = error_message[:500]
        if cancel_requested is not None:
            values["cancel_requested"] = cancel_requested
        if completed_at is not None:
            values["completed_at"] = completed_at

        if values:
            stmt = update(AgentRunModel).where(
                AgentRunModel.tenant_id == tenant_id,
                AgentRunModel.id == run_id,
            )
            # Terminal states are immutable: never overwrite completed/failed/cancelled.
            if status is not None:
                stmt = stmt.where(
                    AgentRunModel.status.notin_(("completed", "failed", "cancelled"))
                )
            await self.session.execute(stmt.values(**values))
            await self.session.commit()

        refetch = (
            select(AgentRunModel)
            .where(
                AgentRunModel.tenant_id == tenant_id,
                AgentRunModel.id == run_id,
            )
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(refetch)
        return result.scalar_one_or_none()

    async def add_step(
        self,
        tenant_id: str,
        *,
        run_id: uuid.UUID,
        step_index: int,
        kind: str,
        status: str,
        tool_name: str | None = None,
        args_json: dict[str, Any] | None = None,
        result_preview: str | None = None,
        duration_ms: int = 0,
    ) -> AgentRunStepModel:
        """Persist a redacted, size-bounded execution step for a tenant-owned run."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        run = await self.get_run(tenant_id, run_id)
        if run is None:
            raise LookupError("Agent run not found for tenant")
        step = AgentRunStepModel(
            id=uuid.uuid4(),
            run_id=run_id,
            tenant_id=tenant_id,
            step_index=max(0, int(step_index)),
            kind=kind,
            tool_name=tool_name[:64] if tool_name else None,
            args_json=_bound_args_json(args_json),
            result_preview=_bound_result_preview(result_preview),
            status=status,
            duration_ms=max(0, int(duration_ms)),
            created_at=datetime.now(UTC),
        )
        self.session.add(step)
        await self.session.commit()
        await self.session.refresh(step)
        return step

    async def list_steps(
        self, tenant_id: str, *, run_id: uuid.UUID
    ) -> list[AgentRunStepModel]:
        """List execution steps for a run strictly scoped by tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = (
            select(AgentRunStepModel)
            .where(
                AgentRunStepModel.tenant_id == tenant_id,
                AgentRunStepModel.run_id == run_id,
            )
            .order_by(AgentRunStepModel.step_index.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def delete_run(self, tenant_id: str, run_id: uuid.UUID) -> bool:
        """Delete a tenant-scoped agent run (cascading agent_run_steps)."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = delete(AgentRunModel).where(
            AgentRunModel.tenant_id == tenant_id,
            AgentRunModel.id == run_id,
        )
        result: Any = await self.session.execute(stmt)
        await self.session.commit()
        return int(result.rowcount or 0) == 1

    async def count_runs(
        self,
        tenant_id: str,
        *,
        owner_user_id: str | None = None,
        status: str | None = None,
    ) -> int:
        """Count total agent runs matching tenant/owner/status filters."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(func.count(AgentRunModel.id)).where(
            AgentRunModel.tenant_id == tenant_id
        )
        if owner_user_id is not None:
            stmt = stmt.where(AgentRunModel.owner_user_id == owner_user_id)
        if status is not None:
            stmt = stmt.where(AgentRunModel.status == status)
        return int((await self.session.execute(stmt)).scalar() or 0)
