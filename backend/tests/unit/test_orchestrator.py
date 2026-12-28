"""Comprehensive unit & ASGI tests for the Canonical AI Orchestrator (Phase J3)."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.core.context import TenantContext
from app.db.repositories.agent_run_repo import AgentRunRepository
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.session import get_db_session
from app.main import app
from app.orchestrator import (
    Orchestrator,
    OrchestratorVerifier,
    RunManager,
    RunRequest,
    RunStatus,
    ToolExecutionContext,
    get_tool_registry,
)
from app.orchestrator.tools import safe_evaluate_arithmetic
from app.providers.base import (
    ProviderCacheTelemetry,
    StreamChunk,
    UpstreamLLMResponse,
)
from app.rag.models import DocumentChunk, RetrievalResult
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt


def _make_headers(
    *,
    tenant_id: str,
    user_id: str = "42",
    permissions: list[str] | None = None,
) -> tuple[dict[str, str], str]:
    token = create_test_jwt(
        sub=user_id,
        tenant_id=tenant_id,
        permissions=permissions if permissions is not None else FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": f"Bearer {token}"}, token


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for frame in raw.strip().split("\n\n"):
        if not frame.strip():
            continue
        event_name = "message"
        data_raw = ""
        for line in frame.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_raw = line[5:].strip()
        if data_raw:
            events.append((event_name, json.loads(data_raw)))
    return events


async def test_single_orchestrator_serves_chat_and_agent_with_real_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both /chat/stream and /agent/tasks/{id}/runs use Orchestrator and record real tokens/cost."""
    tenant_id = f"tenant-j3-{uuid.uuid4().hex[:8]}"
    headers, _ = _make_headers(tenant_id=tenant_id)
    captured_messages: list[list[dict[str, Any]]] = []

    async def fake_stream(**kwargs: Any) -> Any:
        msgs = kwargs.get("messages") or []
        captured_messages.append([{"role": m.role, "content": m.content} for m in msgs])
        yield StreamChunk(
            delta_text="Verified answer.",
            model="gemini-1.5-flash",
            provider="gemini",
        )
        yield StreamChunk(
            delta_text="",
            model="gemini-1.5-flash",
            provider="gemini",
            finish_reason="stop",
            telemetry=ProviderCacheTelemetry(
                provider="gemini",
                model="gemini-1.5-flash",
                uncached_input_tokens=120,
                output_tokens=45,
                actual_cost_usd=0.00042,
            ),
        )

    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_stream_chunks", fake_stream
    )
    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_detailed",
        lambda **kwargs: _fake_detailed_response("Agent verified.", 90, 30, 0.00031),
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Chat stream with explicit history + system instruction
        chat_res = await client.post(
            "/api/v1/chat/stream",
            headers=headers,
            json={
                "prompt": "Follow up question",
                "messages": [
                    {"role": "user", "content": "My project code is ORION-9"},
                    {"role": "assistant", "content": "Noted ORION-9."},
                ],
                "parameters": {
                    "model": "gemini-1.5-flash",
                    "system_instruction": "Always answer crisply.",
                },
            },
        )
        assert chat_res.status_code == 200
        events = _parse_sse(chat_res.text)
        names = [e for e, _ in events]
        assert "status" in names
        assert "token" in names
        assert "telemetry" in names
        assert "done" in names

        # Verify system instruction & conversation history were preserved!
        assert captured_messages
        sent = captured_messages[0]
        assert sent[0] == {"role": "system", "content": "Always answer crisply."}
        assert any("ORION-9" in (m["content"] or "") for m in sent)

        telem = dict(events)["telemetry"]
        assert telem["input_tokens"] == 120
        assert telem["output_tokens"] == 45
        assert telem["cost_usd"] == pytest.approx(0.00042)

        # 2. Agent run via same Orchestrator
        task_res = await client.post(
            "/api/v1/agent/tasks",
            headers=headers,
            json={
                "goal": "Verify orchestrator accounting",
                "model": "gemini-1.5-flash",
            },
        )
        assert task_res.status_code == 201
        task_id = task_res.json()["task_id"]

        run_res = await client.post(
            f"/api/v1/agent/tasks/{task_id}/runs",
            headers=headers,
            json={"async_execution": False, "max_steps": 3},
        )
        assert run_res.status_code == 201
        run_data = run_res.json()
        assert run_data["status"] == "completed"
        assert run_data["final_output"] == "Agent verified."
        assert run_data["input_tokens"] == 90
        assert run_data["output_tokens"] == 30
        assert run_data["tokens_consumed"] == 120
        assert run_data["cost_usd"] == pytest.approx(0.00031)

    # Confirm FinOps ledger captured both chat & agent entries with exact Decimal cost.
    async with get_db_session() as session:
        rows = await FinOpsRepository(session).list_ledger_entries(tenant_id, limit=10)
    assert len(rows) == 2
    by_source = {r.source: r for r in rows}
    assert by_source["chat"].input_tokens == 120
    assert by_source["chat"].output_tokens == 45
    assert by_source["agent"].input_tokens == 90
    assert by_source["agent"].output_tokens == 30
    assert by_source["agent"].request_id is not None


async def _fake_detailed_response(
    text: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    tool_calls: list[dict[str, Any]] | None = None,
) -> UpstreamLLMResponse:
    return UpstreamLLMResponse(
        text=text,
        model="gemini-1.5-flash",
        provider="gemini",
        telemetry=ProviderCacheTelemetry(
            provider="gemini",
            model="gemini-1.5-flash",
            uncached_input_tokens=input_tokens,
            output_tokens=output_tokens,
            actual_cost_usd=cost_usd,
        ),
        tool_calls=tool_calls,
    )


async def test_finn_iam_tools_forward_user_jwt_with_zero_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """finn_iam_profile and finn_iam_sessions call real FinnApiGo paths with 5s timeout & zero JWT leak."""
    settings = get_settings()
    monkeypatch.setattr(settings, "FINNAPIGO_BASE_URL", "https://iam.example.test")
    monkeypatch.setattr(settings, "IAM_TOOL_TIMEOUT_SECONDS", 5.0)

    seen_requests: list[httpx.Request] = []
    seen_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "ok",
                    "data": {
                        "id": 42,
                        "username": "alice",
                        "email": "alice@example.test",
                        "role": "user",
                        "tenantId": "tenant-iam",
                        "emailVerified": True,
                        "mfaEnabled": True,
                        "secretFieldShouldBeDropped": "must-not-appear",
                    },
                },
            )
        if request.url.path == "/api/v1/auth/sessions":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "ok",
                    "data": [
                        {
                            "id": "sess-1",
                            "deviceName": "Laptop",
                            "ipAddress": "203.0.113.5",
                            "lastActiveAt": "2026-12-28T00:00:00Z",
                            "expiresAt": "2026-12-29T00:00:00Z",
                            "isCurrent": True,
                            "refreshTokenHash": "must-not-appear",
                        }
                    ],
                },
            )
        return httpx.Response(500, json={"error": "boom"})

    transport = httpx.MockTransport(handler)

    def _client_factory(timeout_seconds: float) -> httpx.AsyncClient:
        seen_timeouts.append(timeout_seconds)
        return httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(timeout_seconds)
        )

    monkeypatch.setattr("app.orchestrator.tools.build_iam_http_client", _client_factory)

    tenant_id = f"tenant-iam-{uuid.uuid4().hex[:8]}"
    user_jwt = create_test_jwt(
        sub="42",
        tenant_id=tenant_id,
        permissions=["agent:execute", "agent:read", "agent:write"],
    )
    registry = get_tool_registry()
    exec_ctx = ToolExecutionContext(
        tenant_context=TenantContext(
            tenant_id=tenant_id, user_id="42", permissions=["agent:execute"]
        ),
        bearer_token=user_jwt,
        correlation_id="corr-iam-test",
    )

    # 1. Profile tool
    prof_res = await registry.execute("finn_iam_profile", {}, exec_ctx)
    assert prof_res.success is True
    assert prof_res.output["username"] == "alice"
    assert "secretFieldShouldBeDropped" not in prof_res.output
    assert seen_requests[0].headers["authorization"] == f"Bearer {user_jwt}"
    assert seen_requests[0].headers["x-correlation-id"] == "corr-iam-test"
    assert seen_timeouts[0] == 5.0

    # 2. Sessions tool
    sess_res = await registry.execute("finn_iam_sessions", {}, exec_ctx)
    assert sess_res.success is True
    assert sess_res.output["count"] == 1
    assert sess_res.output["sessions"][0]["deviceName"] == "Laptop"
    assert "refreshTokenHash" not in sess_res.output["sessions"][0]
    assert seen_requests[1].url.path == "/api/v1/auth/sessions"
    assert seen_requests[1].headers["authorization"] == f"Bearer {user_jwt}"

    # 3. Missing agent:execute permission denied even with admin role
    denied_ctx = ToolExecutionContext(
        tenant_context=TenantContext(
            tenant_id=tenant_id, user_id="42", roles=["admin"], permissions=[]
        ),
        bearer_token=user_jwt,
    )
    denied = await registry.execute("finn_iam_profile", {}, denied_ctx)
    assert denied.success is False
    assert "missing exact permissions" in (denied.error or "")

    # 4. Run full Orchestrator step with finn_iam_profile and verify zero JWT leak in DB & SSE
    call_count = 0

    async def fake_tool_llm(**kwargs: Any) -> UpstreamLLMResponse:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return await _fake_detailed_response(
                "",
                50,
                20,
                0.0001,
                tool_calls=[
                    {
                        "id": "tc-1",
                        "type": "function",
                        "function": {"name": "finn_iam_profile", "arguments": "{}"},
                    }
                ],
            )
        return await _fake_detailed_response("Your username is alice.", 60, 15, 0.0001)

    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_detailed", fake_tool_llm
    )

    mgr = RunManager()
    task = await mgr.create_task(tenant_id=tenant_id, user_id="42", goal="Who am I?")
    run_events: list[str] = []
    async for ev in Orchestrator().run_stream(
        RunRequest(
            prompt="Who am I?",
            run_id=task.run_id,
            task_id=task.task_id,
            source="agent",
            stream_tokens=False,
        ),
        exec_ctx,
    ):
        run_events.append(ev.to_sse())

    combined_sse = "".join(run_events)
    assert user_jwt not in combined_sse
    assert "Your username is alice." in combined_sse

    async with get_db_session() as session:
        repo = AgentRunRepository(session)
        steps = await repo.list_steps(tenant_id, run_id=uuid.UUID(task.run_id))
    assert any(s.tool_name == "finn_iam_profile" for s in steps)
    for step in steps:
        assert user_jwt not in json.dumps(step.args_json or {})
        assert user_jwt not in (step.result_preview or "")


async def test_finn_iam_error_returns_structured_failure_never_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-200 FinnApiGo responses return structured error payloads without fallback mocks."""
    settings = get_settings()
    monkeypatch.setattr(settings, "FINNAPIGO_BASE_URL", "https://iam.example.test")
    monkeypatch.setattr(
        "app.orchestrator.tools.build_iam_http_client",
        lambda t: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(503, json={"error": "unavailable"})
            ),
            timeout=httpx.Timeout(t),
        ),
    )
    exec_ctx = ToolExecutionContext(
        tenant_context=TenantContext(
            tenant_id="tenant-err", user_id="42", permissions=["agent:execute"]
        ),
        bearer_token="tok-123",
    )
    res = await get_tool_registry().execute("finn_iam_profile", {}, exec_ctx)
    assert res.success is False
    assert res.output["status_code"] == 503


async def test_rag_search_and_verifier_enforce_tenant_isolation_and_real_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Citations come strictly from same-tenant retrieved chunks; foreign chunks are dropped."""

    class FakeRetriever:
        async def retrieve(
            self, query: str, tenant_id: str, top_k: int = 4
        ) -> RetrievalResult:
            return RetrievalResult(
                query=query,
                tenant_id=tenant_id,
                chunks=[
                    DocumentChunk(
                        chunk_id="chk-good",
                        content="Quarterly revenue reached $12M.",
                        tenant_id=tenant_id,
                        source="q3-report.pdf",
                        score=0.87,
                        metadata={"document_id": "doc-1"},
                    ),
                    DocumentChunk(
                        chunk_id="chk-foreign",
                        content="Foreign tenant secret!",
                        tenant_id="tenant-evil",
                        source="evil.pdf",
                        score=0.99,
                    ),
                ],
                total_candidates=2,
                latency_ms=5.0,
            )

    monkeypatch.setattr(
        "app.rag.retriever.get_hybrid_retriever", lambda: FakeRetriever()
    )

    exec_ctx = ToolExecutionContext(
        tenant_context=TenantContext(
            tenant_id="tenant-good", user_id="42", permissions=["rag:read"]
        )
    )
    res = await get_tool_registry().execute(
        "rag_search", {"query": "revenue", "top_k": 4}, exec_ctx
    )
    assert res.success is True
    assert res.output["count"] == 1
    assert res.output["chunks"][0]["chunk_id"] == "chk-good"

    outcome = OrchestratorVerifier.verify(
        final_answer="Revenue was $12M.",
        tenant_id="tenant-good",
        retrieved_chunks=[
            *res.retrieved_chunks,
            {
                "chunk_id": "leak",
                "tenant_id": "tenant-evil",
                "content": "secret",
                "score": 1.0,
            },
        ],
    )
    assert outcome.tenant_violation_detected is True
    assert len(outcome.citations) == 1
    assert outcome.citations[0].document_id == "doc-1"
    assert outcome.citations[0].score == 0.87


def test_calculator_supports_safe_pow_and_rejects_injection() -> None:
    """AST calculator handles +, -, *, /, //, %, bounded ** and blocks code injection."""
    assert safe_evaluate_arithmetic("2 ** 10") == 1024
    assert safe_evaluate_arithmetic("(10 + 5) * 2 // 3") == 10
    assert safe_evaluate_arithmetic("17 % 5") == 2
    for bad in (
        "__import__('os').system('echo pwn')",
        "eval('1+1')",
        "9 ** 9 ** 9",
        "2 ** 1000",
        "open('/etc/passwd')",
        "True + 1",
    ):
        with pytest.raises(ValueError):
            safe_evaluate_arithmetic(bad)


async def test_orchestrator_fails_honestly_when_llm_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Total upstream LLM failure emits error event and marks run failed (never fabricates text)."""
    tenant_id = f"tenant-fail-{uuid.uuid4().hex[:8]}"

    async def fail_llm(**kwargs: Any) -> Any:
        return None

    monkeypatch.setattr("app.orchestrator.engine.call_upstream_llm_detailed", fail_llm)
    mgr = RunManager()
    task = await mgr.create_task(tenant_id=tenant_id, user_id="42", goal="Hello")
    run = await mgr.start_run(
        task.task_id,
        TenantContext(tenant_id=tenant_id, user_id="42", permissions=["agent:execute"]),
        async_execution=False,
    )
    assert run is not None
    assert run.status == RunStatus.FAILED
    assert run.final_output is None
    assert run.error


async def test_agent_runs_and_conversations_persist_and_isolate_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/v1/agent/runs and /api/v1/conversations survive manager restart and isolate owners."""
    tenant_id = f"tenant-iso-{uuid.uuid4().hex[:8]}"
    h_u1, _ = _make_headers(tenant_id=tenant_id, user_id="101")
    h_u2, _ = _make_headers(tenant_id=tenant_id, user_id="102")
    h_other, _ = _make_headers(tenant_id=f"other-{tenant_id}", user_id="101")

    async def fake_stream(**kwargs: Any) -> Any:
        yield StreamChunk(
            delta_text="Hello thread!", model="gemini-1.5-flash", provider="gemini"
        )
        yield StreamChunk(
            delta_text="",
            model="gemini-1.5-flash",
            provider="gemini",
            telemetry=ProviderCacheTelemetry(
                provider="gemini",
                model="gemini-1.5-flash",
                uncached_input_tokens=10,
                output_tokens=5,
                actual_cost_usd=0.00001,
            ),
        )

    monkeypatch.setattr(
        "app.orchestrator.engine.call_upstream_llm_stream_chunks", fake_stream
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. User 101 creates a task
        t1 = await client.post(
            "/api/v1/agent/tasks", headers=h_u1, json={"goal": "User 101 task"}
        )
        assert t1.status_code == 201

        # Fresh RunManager instance still reads from SQL
        fresh_mgr = RunManager()
        listed = await fresh_mgr.list_runs(tenant_id, "101")
        assert listed.total == 1
        assert listed.items[0].prompt == "User 101 task"

        # HTTP list enforces owner & tenant isolation
        r_u1 = await client.get("/api/v1/agent/runs", headers=h_u1)
        assert r_u1.status_code == 200
        assert r_u1.json()["total"] == 1
        assert (await client.get("/api/v1/agent/runs", headers=h_u2)).json()[
            "total"
        ] == 0
        assert (await client.get("/api/v1/agent/runs", headers=h_other)).json()[
            "total"
        ] == 0

        # 2. Persistent conversation lifecycle via /chat/stream + /conversations/*
        conv_uuid = str(uuid.uuid4())
        chat = await client.post(
            "/api/v1/chat/stream",
            headers=h_u1,
            json={"prompt": "Save this turn", "conversation_id": conv_uuid},
        )
        assert chat.status_code == 200
        assert "event: done" in chat.text

        convs = await client.get("/api/v1/conversations", headers=h_u1)
        assert convs.status_code == 200
        assert len(convs.json()["items"]) == 1
        assert convs.json()["items"][0]["id"] == conv_uuid

        msgs = await client.get(
            f"/api/v1/conversations/{conv_uuid}/messages", headers=h_u1
        )
        assert msgs.status_code == 200
        roles = [m["role"] for m in msgs.json()["items"]]
        assert roles == ["user", "assistant"]

        # Owner & tenant isolation on conversations
        assert (
            await client.get(
                f"/api/v1/conversations/{conv_uuid}/messages", headers=h_u2
            )
        ).status_code == 404
        assert (
            await client.delete(f"/api/v1/conversations/{conv_uuid}", headers=h_other)
        ).status_code == 404

        # Delete owned conversation cascades messages
        deleted = await client.delete(
            f"/api/v1/conversations/{conv_uuid}", headers=h_u1
        )
        assert deleted.status_code == 200
        assert deleted.json()["status"] == "deleted"
        assert (await client.get("/api/v1/conversations", headers=h_u1)).json()[
            "items"
        ] == []


async def test_step_persistence_redacts_secrets_and_bounds_sizes() -> None:
    """agent_run_steps caps args_json <= 4KB, result_preview <= 2KB, and redacts sensitive keys."""
    tenant_id = f"tenant-cap-{uuid.uuid4().hex[:8]}"
    async with get_db_session() as session:
        repo = AgentRunRepository(session)
        run = await repo.create_run(
            tenant_id,
            task_id=uuid.uuid4(),
            owner_user_id="42",
            title="Cap test",
            prompt="test",
            status="running",
        )
        step = await repo.add_step(
            tenant_id,
            run_id=run.id,
            step_index=0,
            kind="tool_call",
            status="completed",
            tool_name="finn_iam_profile",
            args_json={
                "authorization": "Bearer secret",
                "big_field": "x" * 6000,
            },
            result_preview="y" * 5000,
        )
    assert len(json.dumps(step.args_json or {}).encode("utf-8")) <= 4096
    assert "Bearer secret" not in json.dumps(step.args_json or {})
    assert step.result_preview is not None and len(step.result_preview) <= 2048
    assert Decimal(str(run.cost_usd)) == Decimal("0")
