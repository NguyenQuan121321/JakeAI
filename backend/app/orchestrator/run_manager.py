"""Durable SQL-backed lifecycle manager for /api/v1/agent/* runs."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.core.config import get_settings
from app.db.repositories.agent_run_repo import AgentRunRepository
from app.db.session import get_db_session
from app.orchestrator.engine import Orchestrator, get_orchestrator
from app.orchestrator.models import (
    OrchestratorEvent,
    RunListResponse,
    RunRequest,
    RunStatus,
    RunSummary,
    StepSummary,
    TaskSummary,
    ToolExecutionContext,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.core.context import TenantContext
    from app.db.models import AgentRunModel, AgentRunStepModel

logger = logging.getLogger(__name__)


def _parse_uuid(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except (ValueError, TypeError):
        return None


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _step_to_summary(step: AgentRunStepModel) -> StepSummary:
    return StepSummary(
        id=str(step.id),
        step_index=int(step.step_index),
        kind=step.kind,
        tool_name=step.tool_name,
        args_json=step.args_json,
        result_preview=step.result_preview,
        status=step.status,
        duration_ms=int(step.duration_ms),
        created_at=_iso_utc(step.created_at) or "",
    )


def _run_to_summary(
    row: AgentRunModel,
    steps: list[AgentRunStepModel] | None = None,
) -> RunSummary:
    in_tok = int(row.input_tokens)
    out_tok = int(row.output_tokens)
    return RunSummary(
        run_id=str(row.id),
        task_id=str(row.task_id),
        tenant_id=row.tenant_id,
        owner_user_id=row.owner_user_id,
        user_id=row.owner_user_id,
        conversation_id=str(row.conversation_id) if row.conversation_id else None,
        title=row.title,
        prompt=row.prompt,
        model=row.model,
        status=RunStatus(row.status),
        final_output=row.final_output,
        input_tokens=in_tok,
        output_tokens=out_tok,
        tokens_consumed=in_tok + out_tok,
        cost_usd=float(row.cost_usd),
        error=row.error_message,
        cancel_requested=bool(row.cancel_requested),
        request_id=row.request_id,
        steps=[_step_to_summary(s) for s in (steps or [])],
        created_at=_iso_utc(row.created_at) or "",
        completed_at=_iso_utc(row.completed_at),
    )


def _run_to_task_summary(row: AgentRunModel) -> TaskSummary:
    ts = _iso_utc(row.created_at) or ""
    return TaskSummary(
        task_id=str(row.task_id),
        run_id=str(row.id),
        tenant_id=row.tenant_id,
        user_id=row.owner_user_id,
        goal=row.prompt,
        title=row.title,
        status=RunStatus(row.status),
        metadata={},
        created_at=ts,
        updated_at=_iso_utc(row.completed_at) or ts,
    )


class RunManager:
    """Manages durable orchestrator tasks/runs in SQL with live SSE fan-out."""

    def __init__(self, orchestrator: Orchestrator | None = None) -> None:
        self._orchestrator = orchestrator
        # Transient in-process signaling only — cleared immediately on completion.
        self._subscribers: dict[str, list[asyncio.Queue[OrchestratorEvent | None]]] = {}
        self._cancel_flags: dict[str, asyncio.Event] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._run_tasks: dict[str, asyncio.Task[None]] = {}

    @property
    def orchestrator(self) -> Orchestrator:
        return self._orchestrator or get_orchestrator()

    async def create_task(
        self,
        *,
        tenant_id: str,
        user_id: str,
        goal: str,
        title: str | None = None,
        model: str | None = None,
        conversation_id: str | None = None,
        request_id: str | None = None,
    ) -> TaskSummary:
        """Persist a new pending task/run row in agent_runs."""
        task_uuid = uuid.uuid4()
        conv_uuid = _parse_uuid(conversation_id) if conversation_id else None
        clean_title = (title or goal.strip().splitlines()[0] or "Agent Task")[:200]
        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            row = await repo.create_run(
                tenant_id,
                task_id=task_uuid,
                owner_user_id=user_id,
                title=clean_title,
                prompt=goal,
                model=model,
                status=RunStatus.PENDING.value,
                conversation_id=conv_uuid,
                request_id=request_id,
            )
        return _run_to_task_summary(row)

    async def get_task(
        self,
        tenant_id: str,
        user_id: str,
        task_id_str: str,
    ) -> TaskSummary | None:
        """Fetch an owner- and tenant-scoped task from SQL."""
        task_uuid = _parse_uuid(task_id_str)
        if task_uuid is None:
            return None
        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            rows = await repo.list_runs_by_task(
                tenant_id, task_id=task_uuid, owner_user_id=user_id
            )
        if not rows:
            return None
        return _run_to_task_summary(rows[0])

    async def verify_ownership(
        self,
        tenant_id: str,
        user_id: str,
        task_id_str: str,
        run_id_str: str | None = None,
    ) -> bool:
        """Return True strictly when caller owns the referenced SQL task (and run)."""
        task_uuid = _parse_uuid(task_id_str)
        if task_uuid is None:
            return False
        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            if run_id_str is not None:
                run_uuid = _parse_uuid(run_id_str)
                if run_uuid is None:
                    return False
                row = await repo.get_run_for_owner(
                    tenant_id,
                    run_uuid,
                    owner_user_id=user_id,
                    task_id=task_uuid,
                )
                return row is not None
            rows = await repo.list_runs_by_task(
                tenant_id, task_id=task_uuid, owner_user_id=user_id
            )
            return len(rows) > 0

    async def list_runs(
        self,
        tenant_id: str,
        user_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
    ) -> RunListResponse:
        """Return paginated owner- and tenant-scoped runs from SQL."""
        safe_limit = max(1, min(limit, 100))
        safe_offset = max(0, offset)
        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            rows = await repo.list_runs(
                tenant_id,
                owner_user_id=user_id,
                status=status,
                limit=safe_limit,
                offset=safe_offset,
            )
            total = await repo.count_runs(
                tenant_id, owner_user_id=user_id, status=status
            )
        return RunListResponse(
            items=[_run_to_summary(row) for row in rows],
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )

    async def get_run(
        self,
        tenant_id: str,
        user_id: str,
        task_id_str: str,
        run_id_str: str,
    ) -> RunSummary | None:
        """Fetch an owner- and tenant-scoped run together with its persisted steps."""
        task_uuid = _parse_uuid(task_id_str)
        run_uuid = _parse_uuid(run_id_str)
        if task_uuid is None or run_uuid is None:
            return None
        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            row = await repo.get_run_for_owner(
                tenant_id, run_uuid, owner_user_id=user_id, task_id=task_uuid
            )
            if row is None:
                return None
            steps = await repo.list_steps(tenant_id, run_id=run_uuid)
        return _run_to_summary(row, steps)

    def _publish(self, run_id_str: str, event: OrchestratorEvent | None) -> None:
        for queue in list(self._subscribers.get(run_id_str, [])):
            queue.put_nowait(event)

    async def _execute_run_to_completion(
        self,
        run_req: RunRequest,
        exec_ctx: ToolExecutionContext,
        run_id_str: str,
    ) -> None:
        cancel_ev = self._cancel_flags.setdefault(run_id_str, asyncio.Event())

        async def _check_cancel() -> bool:
            return cancel_ev.is_set()

        try:
            async for event in self.orchestrator.run_stream(
                run_req, exec_ctx, cancel_check=_check_cancel
            ):
                self._publish(run_id_str, event)
        except Exception as exc:
            logger.warning(
                "Background run %s failed: %s", run_id_str, type(exc).__name__
            )
        finally:
            self._publish(run_id_str, None)
            self._cancel_flags.pop(run_id_str, None)
            self._subscribers.pop(run_id_str, None)

    async def start_run(
        self,
        task_id_str: str,
        context: TenantContext,
        *,
        bearer_token: str | None = None,
        max_steps: int | None = None,
        model: str | None = None,
        async_execution: bool = True,
        request_id: str | None = None,
    ) -> RunSummary | None:
        """Start an orchestrator run for an owned task, durably persisted in SQL."""
        task_uuid = _parse_uuid(task_id_str)
        if task_uuid is None:
            return None

        settings = get_settings()
        default_steps = int(getattr(settings, "ORCHESTRATOR_DEFAULT_MAX_STEPS", 6))
        hard_cap = int(getattr(settings, "ORCHESTRATOR_HARD_MAX_STEPS", 10))
        effective_steps = max(1, min(max_steps or default_steps, hard_cap))

        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            existing_rows = await repo.list_runs_by_task(
                context.tenant_id, task_id=task_uuid, owner_user_id=context.user_id
            )
            if not existing_rows:
                return None
            seed = existing_rows[-1]
            # Reuse the initial pending row created by POST /tasks if untouched.
            if seed.status == RunStatus.PENDING.value and not seed.completed_at:
                run_row = seed
                if model:
                    run_row.model = model[:128]
                    await session.commit()
                    await session.refresh(run_row)
            else:
                run_row = await repo.create_run(
                    context.tenant_id,
                    task_id=task_uuid,
                    owner_user_id=context.user_id,
                    title=seed.title,
                    prompt=seed.prompt,
                    model=model or seed.model,
                    status=RunStatus.PENDING.value,
                    conversation_id=seed.conversation_id,
                    request_id=request_id,
                )

        run_id_str = str(run_row.id)
        effective_model = model or run_row.model or "gemini-1.5-flash"
        run_req = RunRequest(
            prompt=run_row.prompt,
            model=effective_model,
            max_steps=effective_steps,
            task_id=task_id_str,
            run_id=run_id_str,
            conversation_id=str(run_row.conversation_id)
            if run_row.conversation_id
            else None,
            source="agent",
            request_id=request_id or f"agent-{run_id_str}",
            stream_tokens=False,
        )
        exec_ctx = ToolExecutionContext(
            tenant_context=context,
            bearer_token=bearer_token,
            correlation_id=context.correlation_id,
            run_id=run_id_str,
            conversation_id=run_req.conversation_id,
        )

        self._cancel_flags[run_id_str] = asyncio.Event()
        if async_execution:
            task = asyncio.create_task(
                self._execute_run_to_completion(run_req, exec_ctx, run_id_str)
            )
            self._tasks.add(task)
            self._run_tasks[run_id_str] = task

            def _cleanup(done_task: asyncio.Task[None]) -> None:
                self._tasks.discard(done_task)
                if self._run_tasks.get(run_id_str) is done_task:
                    self._run_tasks.pop(run_id_str, None)

            task.add_done_callback(_cleanup)
            return _run_to_summary(run_row)

        await self._execute_run_to_completion(run_req, exec_ctx, run_id_str)
        updated = await self.get_run(
            context.tenant_id, context.user_id, task_id_str, run_id_str
        )
        return updated or _run_to_summary(run_row)

    async def shutdown_background_tasks(self) -> None:
        """Cancel and await background run tasks bound to the current event loop."""
        loop = asyncio.get_running_loop()
        loop_tasks = [
            task
            for task in list(self._tasks)
            if not task.done() and task.get_loop() is loop
        ]
        for task in loop_tasks:
            task.cancel()
        if loop_tasks:
            await asyncio.gather(*loop_tasks, return_exceptions=True)
        for task in loop_tasks:
            self._tasks.discard(task)
        for rid, task in list(self._run_tasks.items()):
            if task in loop_tasks or task.done():
                self._run_tasks.pop(rid, None)

    async def cancel_run(
        self,
        tenant_id: str,
        user_id: str,
        task_id_str: str,
        run_id_str: str,
    ) -> RunSummary | None:
        """Cooperatively cancel a non-terminal owned run (terminal states stay immutable)."""
        task_uuid = _parse_uuid(task_id_str)
        run_uuid = _parse_uuid(run_id_str)
        if task_uuid is None or run_uuid is None:
            return None

        should_cancel_bg = False
        async with get_db_session() as session:
            repo = AgentRunRepository(session)
            row = await repo.get_run_for_owner(
                tenant_id, run_uuid, owner_user_id=user_id, task_id=task_uuid
            )
            if row is None:
                return None
            if not RunStatus(row.status).is_terminal:
                should_cancel_bg = True
                row = (
                    await repo.update_run(
                        tenant_id,
                        run_uuid,
                        status=RunStatus.CANCELLED.value,
                        cancel_requested=True,
                        completed_at=datetime.now(UTC),
                    )
                    or row
                )
            steps = await repo.list_steps(tenant_id, run_id=run_uuid)
            summary = _run_to_summary(row, steps)

        if should_cancel_bg:
            flag = self._cancel_flags.get(run_id_str)
            if flag is not None:
                flag.set()
            bg_task = self._run_tasks.get(run_id_str)
            if bg_task is not None and not bg_task.done():
                bg_task.cancel()
        return summary

    def _replay_terminal_events(self, run: RunSummary) -> list[OrchestratorEvent]:
        events: list[OrchestratorEvent] = []
        for step in run.steps:
            if step.kind == "tool_call":
                events.append(
                    OrchestratorEvent(
                        event="tool_call",
                        data={
                            "step": step.step_index + 1,
                            "tool": step.tool_name or "",
                            "args": step.args_json or {},
                            "status": step.status,
                            "duration_ms": step.duration_ms,
                            "result_preview": step.result_preview,
                        },
                    )
                )
            elif step.kind == "error":
                events.append(
                    OrchestratorEvent(
                        event="error",
                        data={
                            "code": "RUN_STEP_ERROR",
                            "message": step.result_preview or "Step failed",
                            "retryable": False,
                        },
                    )
                )
            else:
                events.append(
                    OrchestratorEvent(
                        event="status",
                        data={
                            "stage": "verifying"
                            if step.kind == "verification"
                            else "thinking",
                            "message": step.result_preview or step.kind,
                            "step": step.step_index + 1,
                        },
                    )
                )
        if run.final_output:
            events.append(
                OrchestratorEvent(
                    event="token",
                    data={
                        "content": run.final_output,
                        "delta": run.final_output,
                        "token": run.final_output,
                    },
                )
            )
        events.append(
            OrchestratorEvent(
                event="telemetry",
                data={
                    "model": run.model or "",
                    "provider": "",
                    "input_tokens": run.input_tokens,
                    "output_tokens": run.output_tokens,
                    "cost_usd": run.cost_usd,
                    "latency_ms": 0,
                },
            )
        )
        if run.status == RunStatus.FAILED:
            events.append(
                OrchestratorEvent(
                    event="error",
                    data={
                        "code": "RUN_FAILED",
                        "message": run.error or "Agent run failed.",
                        "retryable": False,
                    },
                )
            )
        else:
            finish = "cancelled" if run.status == RunStatus.CANCELLED else "stop"
            events.append(
                OrchestratorEvent(
                    event="done",
                    data={
                        "run_id": run.run_id,
                        "conversation_id": run.conversation_id or "",
                        "finish_reason": finish,
                    },
                )
            )
        return events

    async def stream_run_events(
        self,
        tenant_id: str,
        user_id: str,
        task_id_str: str,
        run_id_str: str,
    ) -> AsyncIterator[str]:
        """Stream live SSE events or replay persisted steps for terminal runs."""
        run = await self.get_run(tenant_id, user_id, task_id_str, run_id_str)
        if run is None:
            return
        if run.status.is_terminal:
            for ev in self._replay_terminal_events(run):
                yield ev.to_sse()
            return

        queue: asyncio.Queue[OrchestratorEvent | None] = asyncio.Queue()
        self._subscribers.setdefault(run_id_str, []).append(queue)
        try:
            # Re-check terminal status after subscribing to close the race window.
            refreshed = await self.get_run(tenant_id, user_id, task_id_str, run_id_str)
            if refreshed is not None and refreshed.status.is_terminal:
                for ev in self._replay_terminal_events(refreshed):
                    yield ev.to_sse()
                return

            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=1.0)
                except TimeoutError:
                    current = await self.get_run(
                        tenant_id, user_id, task_id_str, run_id_str
                    )
                    if current is None or current.status.is_terminal:
                        break
                    continue
                if item is None:
                    break
                yield item.to_sse()
                if item.event in ("done", "error"):
                    break
        finally:
            subs = self._subscribers.get(run_id_str)
            if subs and queue in subs:
                subs.remove(queue)
                if not subs:
                    self._subscribers.pop(run_id_str, None)


_run_manager: RunManager | None = None


def get_run_manager() -> RunManager:
    """Return the singleton durable RunManager."""
    global _run_manager
    if _run_manager is None:
        _run_manager = RunManager()
    return _run_manager
