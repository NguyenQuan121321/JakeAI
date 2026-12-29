"""Unit tests covering Anthropic tool streaming, all 5 SQL repositories,
orchestrator edge paths, llm_provider streaming, code optimizer, and RAG task queue.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.context import TenantContext
from app.core.llm_provider import call_upstream_llm_stream_chunks
from app.db.repositories.byok_repo import BYOKRepository
from app.db.repositories.conversation_repo import ConversationRepository
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.repositories.rag_document_repo import RAGDocumentRepository
from app.db.session import get_db_session
from app.optimizer.ast_skeletonizer import get_code_skeletonizer
from app.optimizer.code_context_compressor import get_code_context_compressor
from app.optimizer.contracts import OptimizationLevel
from app.orchestrator.engine import (
    Orchestrator,
    _estimate_cost_decimal,
    _normalize_tool_call,
    _redact_value,
    _safe_preview,
)
from app.orchestrator.models import (
    OrchestratorEvent,
    RunRequest,
    ToolExecutionContext,
)
from app.orchestrator.run_manager import RunManager
from app.providers.anthropic import AnthropicAdapter
from app.providers.base import (
    ChatMessage,
    ProviderCacheTelemetry,
    ProviderRequest,
    StreamChunk,
    UpstreamLLMResponse,
)
from app.providers.errors import (
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.rag.ingestion import DocumentIngestRequest, DocumentIngestResponse
from app.rag.tasks import (
    IngestionTaskManager,
    IngestionTaskStatus,
    get_task_manager,
    reset_task_manager,
)

# ---------------------------------------------------------------------------
# 1. AnthropicAdapter.stream() (tool_use, input_json_delta, errors)
# ---------------------------------------------------------------------------


def _sse_bytes(events: list[dict[str, Any]], *, include_done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(ev)}\n\n" for ev in events]
    if include_done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_anthropic_stream_emits_tool_use_text_and_usage_telemetry() -> None:
    sse_payload = _sse_bytes(
        [
            {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 10,
                    }
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_123",
                    "name": "calculator",
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"expression": "2+2"}',
                },
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "Result is 4."},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 25},
            },
        ]
    )

    class _StreamingBytes(httpx.AsyncByteStream):
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        async def __aiter__(self) -> Any:
            yield self._payload

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_StreamingBytes(sse_payload),
        )

    adapter = AnthropicAdapter()
    req = ProviderRequest(
        model="claude-3-5-sonnet-20241022",
        prompt="Compute 2+2",
        messages=[ChatMessage(role="user", content="Compute 2+2")],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "calculator",
                    "description": "math",
                    "parameters": {"type": "object"},
                },
            }
        ],
        api_key="sk-ant-test-key",
        tenant_id="tenant-anth",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chunks = [ch async for ch in adapter.stream(req, client=client)]

    tool_starts = [
        ch
        for ch in chunks
        if ch.tool_call_chunks and ch.tool_call_chunks[0].get("id") == "toolu_123"
    ]
    assert len(tool_starts) == 1
    assert tool_starts[0].tool_call_chunks[0]["function"]["name"] == "calculator"
    assert any(
        ch.tool_call_chunks
        and '{"expression": "2+2"}'
        in ch.tool_call_chunks[0]["function"].get("arguments", "")
        for ch in chunks
    )
    assert any(ch.delta_text == "Result is 4." for ch in chunks)
    assert any(ch.finish_reason == "tool_use" for ch in chunks)
    tel_chunks = [ch.telemetry for ch in chunks if ch.telemetry is not None]
    assert len(tel_chunks) == 1
    assert tel_chunks[0].uncached_input_tokens == 100
    assert tel_chunks[0].cached_tokens == 20
    assert tel_chunks[0].cache_write_tokens == 10
    assert tel_chunks[0].output_tokens == 25


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_exc"),
    [
        ("http429", ProviderError),
        ("timeout", ProviderTimeoutError),
        ("connect", ProviderUnavailableError),
    ],
)
async def test_anthropic_stream_error_normalization(
    mode: str, expected_exc: type[Exception]
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        if mode == "http429":
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out")
        raise httpx.ConnectError("connection refused")

    adapter = AnthropicAdapter()
    req = ProviderRequest(
        model="claude-3-5-sonnet-20241022",
        prompt="hello",
        api_key="sk-ant-test-key",
        tenant_id="tenant-anth-err",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(expected_exc):
            async for _ in adapter.stream(req, client=client):
                pass


# ---------------------------------------------------------------------------
# 2. All 5 SQL Repositories
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rag_document_repository_full_lifecycle() -> None:
    tenant_id = f"tenant-rag-repo-{uuid.uuid4().hex[:8]}"
    async with get_db_session() as session:
        repo = RAGDocumentRepository(session)
        with pytest.raises(ValueError, match="tenant_id"):
            await repo.list_documents("")

        doc = await repo.create_document(
            tenant_id,
            created_by="42",
            filename="guide.pdf",
            content_type="application/pdf",
            byte_size=2048,
            embedding_model="BAAI/bge-small-en-v1.5",
            embedding_dim=384,
            qdrant_collection="jakeai_docs",
        )
        assert await repo.get_document(tenant_id, doc.id) is not None
        assert await repo.get_document("other-tenant", doc.id) is None

        updated = await repo.update_status(
            tenant_id, doc.id, status="ready", chunk_count=5
        )
        assert updated is not None and updated.status == "ready"
        assert await repo.count_ready_documents(tenant_id) == 1
        assert (
            await repo.update_status(tenant_id, uuid.uuid4(), status="failed") is None
        )

        await repo.update_status(
            tenant_id, doc.id, status="deleting", error_message="cleanup"
        )
        assert await repo.list_documents(tenant_id, include_deleting=False) == []
        assert len(await repo.list_documents(tenant_id, include_deleting=True)) == 1

        assert await repo.delete_document(tenant_id, doc.id) is True
        assert await repo.delete_document(tenant_id, doc.id) is False


@pytest.mark.asyncio
async def test_byok_repository_cas_and_tenant_isolation() -> None:
    tenant_id = f"tenant-byok-repo-{uuid.uuid4().hex[:8]}"
    async with get_db_session() as session:
        repo = BYOKRepository(session)
        with pytest.raises(ValueError, match="tenant_id"):
            await repo.get_key("", "openai")

        inserted = await repo.insert_key(
            tenant_id,
            provider="openai",
            key_id="k1",
            ciphertext=b"cipher",
            nonce=b"nonce1234567",
            aad_revision=1,
            key_last4="9999",
            status="active",
            created_by="42",
        )
        assert inserted is True
        dup = await repo.insert_key(
            tenant_id,
            provider="openai",
            key_id="k1",
            ciphertext=b"cipher",
            nonce=b"nonce1234567",
            aad_revision=1,
            key_last4="9999",
            status="active",
            created_by="42",
        )
        assert dup is False

        assert await repo.get_key(tenant_id, "openai") is not None
        assert len(await repo.list_keys(tenant_id)) == 1
        assert len(await repo.scan_batch(tenant_id=tenant_id)) == 1

        assert (
            await repo.update_key_cas(
                tenant_id,
                provider="openai",
                expected_revision=99,
                key_id="k2",
                ciphertext=b"c2",
                nonce=b"n2",
                new_revision=2,
                key_last4="1111",
                status="active",
            )
            is False
        )
        assert (
            await repo.update_key_cas(
                tenant_id,
                provider="openai",
                expected_revision=1,
                key_id="k2",
                ciphertext=b"c2",
                nonce=b"n2",
                new_revision=2,
                key_last4="1111",
                status="active",
            )
            is True
        )
        assert (
            await repo.delete_key_cas(tenant_id, provider="openai", expected_revision=1)
            is False
        )
        assert (
            await repo.delete_key_cas(tenant_id, provider="openai", expected_revision=2)
            is True
        )


@pytest.mark.asyncio
async def test_conversation_repository_lifecycle_and_errors() -> None:
    tenant_id = f"tenant-conv-repo-{uuid.uuid4().hex[:8]}"
    async with get_db_session() as session:
        repo = ConversationRepository(session)
        with pytest.raises(ValueError, match="tenant_id"):
            await repo.list_conversations("", user_id="42")

        conv = await repo.create_conversation(
            tenant_id, user_id="42", title="Thread A", model="gemini-1.5-flash"
        )
        assert await repo.get_conversation(tenant_id, conv.id, user_id="42") is not None
        assert await repo.get_conversation(tenant_id, conv.id, user_id="99") is None
        assert len(await repo.list_conversations(tenant_id, user_id="42")) == 1

        with pytest.raises(LookupError):
            await repo.add_message(
                tenant_id,
                conversation_id=uuid.uuid4(),
                role="user",
                content="missing",
            )

        await repo.add_message(
            tenant_id,
            conversation_id=conv.id,
            role="user",
            content="hello",
            request_id="req-1",
        )
        msgs = await repo.list_messages(tenant_id, conversation_id=conv.id)
        assert len(msgs) == 1 and msgs[0].content == "hello"

        assert await repo.delete_conversation(tenant_id, conv.id, user_id="99") is False
        assert await repo.delete_conversation(tenant_id, conv.id, user_id="42") is True


@pytest.mark.asyncio
async def test_finops_repository_budgets_ledger_and_kpis() -> None:
    tenant_id = f"tenant-fin-repo-{uuid.uuid4().hex[:8]}"
    async with get_db_session() as session:
        repo = FinOpsRepository(session)
        with pytest.raises(ValueError, match="tenant_id"):
            await repo.get_budget("")

        assert await repo.get_budget(tenant_id) is None
        created = await repo.upsert_budget(
            tenant_id,
            monthly_token_limit=500_000,
            monthly_budget_usd=Decimal("10.0"),
            soft_warn_pct=75,
            updated_by="42",
        )
        assert created.monthly_token_limit == 500_000
        updated = await repo.upsert_budget(
            tenant_id,
            monthly_token_limit=900_000,
            monthly_budget_usd=Decimal("20.0"),
            soft_warn_pct=85,
            updated_by="42",
        )
        assert updated.monthly_token_limit == 900_000

        ts = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        assert (
            await repo.insert_ledger_entry(
                tenant_id,
                user_id="42",
                idempotency_key="idem-1",
                provider="openai",
                model="gpt-4o-mini",
                source="chat",
                input_tokens=100,
                output_tokens=50,
                cost_usd=Decimal("0.0025"),
                latency_ms=120,
                created_at=ts,
            )
            is True
        )
        assert (
            await repo.insert_ledger_entry(
                tenant_id,
                user_id="42",
                idempotency_key="idem-1",
                provider="openai",
                model="gpt-4o-mini",
                source="chat",
                input_tokens=100,
                output_tokens=50,
                cost_usd=Decimal("0.0025"),
                latency_ms=120,
                created_at=ts,
            )
            is False
        )

        entries = await repo.list_ledger_entries(tenant_id, period="2026-12")
        assert len(entries) == 1
        tokens, cost = await repo.aggregate_monthly_usage(tenant_id, "2026-12")
        assert tokens == 150
        assert cost == Decimal("0.0025")
        kpis = await repo.aggregate_dashboard_kpis(tenant_id)
        assert kpis["total_requests"] == 1
        assert kpis["model_distribution"] == {"openai": 100.0}


# ---------------------------------------------------------------------------
# 3. Orchestrator helpers, edge paths & RunManager live streaming
# ---------------------------------------------------------------------------


def test_orchestrator_pure_helpers() -> None:
    secret = "dummy-bearer-token-for-redaction-test"
    redacted = _redact_value(
        {"authorization": secret, "nested": [{"token": "abc", "ok": 1}]},
        bearer_token=secret,
    )
    assert secret not in json.dumps(redacted)
    assert len(_safe_preview("x" * 5000)) <= 2048

    cid, name, args = _normalize_tool_call(
        {"type": "tool_use", "id": "tu_1", "name": "calculator", "input": {"a": 1}},
        "fb",
    )
    assert (cid, name, args) == ("tu_1", "calculator", {"a": 1})

    _, name2, args2 = _normalize_tool_call(
        {"function": {"name": "calculator", "arguments": "{bad-json"}},
        "fb2",
    )
    assert name2 == "calculator" and args2 == {}

    _, _, args3 = _normalize_tool_call(
        {"function": {"name": "system_time", "arguments": 123}},
        "fb3",
    )
    assert args3 == {}
    assert _estimate_cost_decimal("gemini-1.5-flash", 100, 50) >= Decimal("0")


@pytest.mark.asyncio
async def test_orchestrator_stream_fallback_exception_cancel_and_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orch = Orchestrator()
    tenant_id = f"tenant-edge-{uuid.uuid4().hex[:8]}"
    ctx = ToolExecutionContext(
        tenant_context=TenantContext(
            tenant_id=tenant_id, user_id="42", permissions=["chat:write"]
        ),
        correlation_id="corr-edge",
    )

    # 1. Stream raises NotImplementedError -> falls back cleanly to detailed()
    async def no_stream(**_kwargs: Any) -> Any:
        raise NotImplementedError("stream unsupported")
        yield  # pragma: no cover

    async def ok_detailed(**_kwargs: Any) -> UpstreamLLMResponse:
        return UpstreamLLMResponse(
            text="Fallback detailed reply.",
            model="gemini-1.5-flash",
            provider="gemini",
            telemetry=ProviderCacheTelemetry(
                provider="gemini",
                model="gemini-1.5-flash",
                uncached_input_tokens=20,
                output_tokens=6,
            ),
        )

    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_stream_chunks", no_stream
    )
    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_detailed", ok_detailed
    )
    fb_events = [
        ev
        async for ev in orch.run_stream(
            RunRequest(
                prompt="Summarize context",
                rag_context="Revenue grew 10% year over year.",
                dynamic_context="User prefers concise bullet points.",
                enable_tools=False,
            ),
            ctx,
        )
    ]
    assert fb_events[-1].event == "done"

    # 2. Stream raises unexpected error -> honest error event
    async def boom_stream(**_kwargs: Any) -> Any:
        raise RuntimeError("upstream blew up with sk-proj-12345678901234567890")
        yield  # pragma: no cover

    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_stream_chunks", boom_stream
    )
    err_events = [
        ev
        async for ev in orch.run_stream(
            RunRequest(prompt="Fail please", enable_tools=False),
            ctx,
        )
    ]
    assert err_events[-1].event == "error"
    assert "sk-proj-" not in json.dumps(err_events[-1].data)

    # 3. CancelledError during stream -> exits gracefully
    async def cancel_stream(**_kwargs: Any) -> Any:
        raise asyncio.CancelledError
        yield  # pragma: no cover

    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_stream_chunks", cancel_stream
    )
    cancel_events = [
        ev
        async for ev in orch.run_stream(
            RunRequest(prompt="Cancel mid-stream", enable_tools=False),
            ctx,
        )
    ]
    assert all(ev.event != "done" for ev in cancel_events)


@pytest.mark.asyncio
async def test_run_manager_live_subscriber_and_shutdown() -> None:
    tenant_id = f"tenant-live-{uuid.uuid4().hex[:8]}"
    user_id = "42"
    mgr = RunManager()
    task = await mgr.create_task(tenant_id=tenant_id, user_id=user_id, goal="Live run")
    run_id = task.run_id or ""

    # Missing/invalid UUID returns empty stream / None
    assert await mgr.cancel_run(tenant_id, user_id, "bad", "bad") is None
    missing_frames = [
        f
        async for f in mgr.stream_run_events(
            tenant_id, user_id, str(uuid.uuid4()), str(uuid.uuid4())
        )
    ]
    assert missing_frames == []

    # Live SSE subscriber receives published events and stops on done
    frames: list[str] = []

    async def consume() -> None:
        async for frame in mgr.stream_run_events(
            tenant_id, user_id, task.task_id, run_id
        ):
            frames.append(frame)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    mgr._publish(run_id, OrchestratorEvent(event="status", data={"stage": "thinking"}))
    mgr._publish(run_id, OrchestratorEvent(event="token", data={"content": "hi"}))
    mgr._publish(
        run_id,
        OrchestratorEvent(
            event="done", data={"run_id": run_id, "finish_reason": "stop"}
        ),
    )
    await asyncio.wait_for(consumer, timeout=2.0)
    assert any("event: status" in f for f in frames)
    assert any("event: done" in f for f in frames)

    # shutdown_background_tasks cancels sleeping tasks cleanly
    async def sleeper() -> None:
        await asyncio.sleep(30)

    sleep_task = asyncio.create_task(sleeper())
    mgr._tasks.add(sleep_task)
    await mgr.shutdown_background_tasks()
    assert sleep_task.cancelled()


# ---------------------------------------------------------------------------
# 4. llm_provider.call_upstream_llm_stream_chunks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_upstream_llm_stream_chunks_forwards_chunks() -> None:
    async def fake_stream(**_kwargs: Any) -> Any:
        yield StreamChunk(
            delta_text="chunk-1", model="gemini-1.5-flash", provider="gemini"
        )
        yield StreamChunk(
            delta_text="",
            model="gemini-1.5-flash",
            provider="gemini",
            finish_reason="stop",
        )

    fake_failover = AsyncMock()
    fake_failover.stream_with_failover = fake_stream

    with (
        patch("app.core.llm_provider.get_failover_manager", return_value=fake_failover),
        patch(
            "app.core.llm_provider.resolve_provider_credentials",
            new=AsyncMock(return_value="test-key"),
        ),
    ):
        chunks = [
            ch
            async for ch in call_upstream_llm_stream_chunks(
                prompt="hello", tenant_id="tenant-llm", model="gemini-1.5-flash"
            )
        ]
    assert len(chunks) == 2
    assert chunks[0].delta_text == "chunk-1"


# ---------------------------------------------------------------------------
# 5. Pure-Python AST Skeletonizer, Code Context Compressor & RAG Task Queue
# ---------------------------------------------------------------------------


def test_ast_skeletonizer_and_code_context_compressor() -> None:
    skel = get_code_skeletonizer()
    sample = (
        "class Service:\n"
        '    """Service doc."""\n'
        "    def __init__(self, x: int) -> None:\n"
        "        self.x = x\n"
        "    def compute(self, y: int) -> int:\n"
        '        """Compute sum."""\n'
        "        total = self.x + y\n"
        "        return total\n"
    )
    res = skel.skeletonize_python(sample, level=OptimizationLevel.BALANCED)
    assert res.success is True
    assert res.functions_skeletonized >= 1
    assert "Compute sum." in res.skeleton_code

    cons = skel.skeletonize_python(sample, level=OptimizationLevel.CONSERVATIVE)
    assert cons.success is True and cons.functions_skeletonized == 0

    bad = skel.skeletonize_python("def broken(: pass")
    assert bad.success is False and "SyntaxError" in (bad.error or "")

    md = f"Here:\n```python\n{sample}```\n"
    assert "..." in skel.skeletonize_markdown_blocks(md)

    comp = get_code_context_compressor()
    # Non-coding workload is a strict no-op
    noop = comp.compress_code_context("hello world", is_coding_workload=False)
    assert noop.tokens_saved == 0

    # Lockfile noise omitted
    lock = comp.compress_code_context("a\nb\nc\n", filename="package-lock.json")
    assert lock.generated_files_omitted == 1

    # Diff pruning collapses long unchanged context
    unchanged = "\n".join(f" line {i}" for i in range(15))
    diff = f"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,15 +1,15 @@\n{unchanged}\n+new line\n"
    pruned = comp.compress_code_context(diff, is_coding_workload=True)
    assert pruned.diff_lines_pruned > 0


@pytest.mark.asyncio
async def test_rag_ingestion_task_manager_memory_lifecycle() -> None:
    reset_task_manager()
    mgr = get_task_manager()
    assert isinstance(mgr, IngestionTaskManager)
    mgr._redis_available = False
    mgr._redis_retry_after = float("inf")
    await mgr.clear()
    try:
        req = DocumentIngestRequest(content="Hello world", source="doc.txt")
        enq = await mgr.enqueue(req, tenant_id="tenant-q")
        assert enq.status == IngestionTaskStatus.QUEUED
        assert await mgr.get_task(enq.task_id, tenant_id="other-tenant") is None

        claimed = await mgr.claim_next_task()
        assert claimed is not None and claimed.status == IngestionTaskStatus.PROCESSING

        await mgr.complete_task(
            enq.task_id,
            DocumentIngestResponse(
                document_id="doc-1",
                indexed_chunks=1,
                chunk_ids=["c1"],
                source="doc.txt",
                tenant_id="tenant-q",
            ),
        )
        done = await mgr.get_task(enq.task_id, tenant_id="tenant-q")
        assert done is not None and done.status == IngestionTaskStatus.COMPLETED

        await mgr.fail_task(enq.task_id, "simulated error")
        failed = await mgr.get_task(enq.task_id, tenant_id="tenant-q")
        assert failed is not None and failed.status == IngestionTaskStatus.FAILED
        assert failed.error == "simulated error"
        assert await mgr.claim_next_task() is None
    finally:
        await mgr.clear()
        reset_task_manager()
