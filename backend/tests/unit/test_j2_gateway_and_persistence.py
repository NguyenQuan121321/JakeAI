"""Comprehensive Phase J2 unit tests for unified LLM gateway and SQL persistence."""

from __future__ import annotations

import base64
import json
import secrets
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from sqlalchemy import inspect, select

from app.core.byok import BYOKManager
from app.core.byok_storage import SQLBYOKStore
from app.core.config import get_settings
from app.db.models import MessageModel
from app.db.repositories.agent_run_repo import AgentRunRepository
from app.db.repositories.conversation_repo import ConversationRepository
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.repositories.rag_document_repo import RAGDocumentRepository
from app.db.session import close_db_engine, get_db_session
from app.finops.ledger import FinOpsLedger
from app.finops.service import get_finops_service
from app.main import app
from app.optimizer.semantic_cache import ExactCacheManager
from app.providers.base import (
    ProviderCacheTelemetry,
    ProviderRequest,
    StreamChunk,
    UpstreamLLMResponse,
)
from app.providers.errors import (
    ErrorCategory,
    ProviderError,
    ProviderUnavailableError,
)
from app.providers.gemini import GeminiAdapter
from app.providers.openai_compatible import (
    DeepSeekAdapter,
    GroqAdapter,
    LocalModelAdapter,
    OpenAIAdapter,
    OpenAICompatibleAdapter,
    OpenRouterAdapter,
)
from app.routing.failover import FailoverConfig, FailoverManager
from app.routing.router import RoutingDecision
from app.services.ai_gateway import (
    GatewayChatRequest,
    GatewayInferenceProxy,
    QuotaManager,
)
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _auth_headers(tenant_id: str, user_id: str = "j2-user") -> dict[str, str]:
    token = create_test_jwt(
        sub=user_id,
        tenant_id=tenant_id,
        roles=["tenant_admin"],
        permissions=FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("adapter_cls", "expected_provider", "expected_host"),
    [
        (OpenAIAdapter, "openai", "api.openai.com"),
        (OpenRouterAdapter, "openrouter", "openrouter.ai"),
        (GroqAdapter, "groq", "api.groq.com"),
        (DeepSeekAdapter, "deepseek", "api.deepseek.com"),
        (LocalModelAdapter, "local", "localhost"),
    ],
)
async def test_openai_compatible_presets_stream_include_usage(
    adapter_cls: type[OpenAICompatibleAdapter],
    expected_provider: str,
    expected_host: str,
) -> None:
    """All 5 OpenAI-compatible presets share one adapter and capture trailing usage."""
    assert issubclass(adapter_cls, OpenAICompatibleAdapter)
    adapter = adapter_cls()
    assert adapter.provider_name == expected_provider

    captured_body: dict[str, Any] = {}
    captured_host = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_body, captured_host
        captured_host = request.url.host
        captured_body = json.loads(request.content.decode("utf-8"))
        sse = (
            'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":" world"},"finish_reason":"stop"}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":14,"completion_tokens":6,"total_tokens":20}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=sse,
        )

    req = ProviderRequest(
        tenant_id="tenant-j2-oai",
        model="gpt-4o-mini",
        prompt="Say hello world",
        api_key=secrets.token_urlsafe(18),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chunks = [c async for c in adapter.stream(req, client=client)]

    assert expected_host in captured_host
    assert captured_body.get("stream") is True
    assert captured_body.get("stream_options") == {"include_usage": True}

    combined = "".join(c.delta_text for c in chunks)
    assert combined == "Hello world"
    telemetry_chunks = [c for c in chunks if c.telemetry is not None]
    assert len(telemetry_chunks) >= 1
    final_tel = telemetry_chunks[-1].telemetry
    assert final_tel is not None
    assert final_tel.uncached_input_tokens == 14
    assert final_tel.output_tokens == 6


@pytest.mark.parametrize("model_name", ["gemini-1.5-flash", "gemini-2.5-flash"])
async def test_gemini_adapter_preserves_model_and_supports_tools_and_schema(
    model_name: str,
) -> None:
    """GeminiAdapter never rewrites model names and translates tools/response_format."""
    adapter = GeminiAdapter()
    captured_url = ""
    captured_payload: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_url, captured_payload
        captured_url = str(request.url)
        captured_payload = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "get_balance",
                                        "args": {"account": "checking"},
                                    }
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 21,
                    "candidatesTokenCount": 9,
                    "totalTokenCount": 30,
                },
            },
        )

    req = ProviderRequest(
        tenant_id="tenant-j2-gemini",
        model=model_name,
        prompt="Check my balance",
        api_key=secrets.token_urlsafe(18),
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "get_balance",
                    "description": "Return account balance",
                    "parameters": {
                        "type": "object",
                        "properties": {"account": {"type": "string"}},
                    },
                },
            }
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "balance",
                "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            },
        },
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resp = await adapter.complete(req, client=client)

    assert f"/models/{model_name}:generateContent" in captured_url
    assert "gemini-flash-latest" not in captured_url
    assert "tools" in captured_payload
    assert (
        captured_payload["tools"][0]["functionDeclarations"][0]["name"] == "get_balance"
    )
    gen_cfg = captured_payload.get("generationConfig", {})
    assert gen_cfg.get("responseMimeType") == "application/json"
    assert gen_cfg.get("responseSchema") == {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
    }
    assert resp.model == model_name
    assert resp.tool_calls is not None
    assert resp.tool_calls[0]["function"]["name"] == "get_balance"
    assert resp.telemetry.uncached_input_tokens == 21
    assert resp.telemetry.output_tokens == 9


async def test_gemini_adapter_stream_captures_usage_metadata() -> None:
    """GeminiAdapter streaming parses usageMetadata into StreamChunk.telemetry."""
    adapter = GeminiAdapter()

    def handler(request: httpx.Request) -> httpx.Response:
        assert "/models/gemini-2.5-flash:streamGenerateContent" in str(request.url)
        sse = (
            'data: {"candidates":[{"content":{"parts":[{"text":"Part 1 "}]}}]}\n\n'
            'data: {"candidates":[{"content":{"parts":[{"text":"Part 2"}]},"finishReason":"STOP"}],'
            '"usageMetadata":{"promptTokenCount":18,"candidatesTokenCount":7,"totalTokenCount":25}}\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=sse,
        )

    req = ProviderRequest(
        tenant_id="tenant-j2-gemini-stream",
        model="gemini-2.5-flash",
        prompt="Stream test",
        api_key=secrets.token_urlsafe(18),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chunks = [c async for c in adapter.stream(req, client=client)]

    assert "".join(c.delta_text for c in chunks) == "Part 1 Part 2"
    final = next(c for c in reversed(chunks) if c.telemetry is not None)
    assert final.telemetry is not None
    assert final.telemetry.uncached_input_tokens == 18
    assert final.telemetry.output_tokens == 7


async def test_gateway_stream_persists_real_upstream_usage_in_sql_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming completion settles real upstream SSE usage into SQL finops_ledger."""
    await close_db_engine()
    tenant_id = f"tenant-j2-stream-usage-{uuid.uuid4().hex[:8]}"

    def handler(_request: httpx.Request) -> httpx.Response:
        sse = (
            'data: {"choices":[{"delta":{"content":"Verified "}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":120,"completion_tokens":45,"total_tokens":165}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=sse,
        )

    adapter = OpenAIAdapter()

    async def stream_from_mock(
        *_args: Any, **_kwargs: Any
    ) -> AsyncIterator[StreamChunk]:
        req = ProviderRequest(
            tenant_id=tenant_id,
            model="gpt-4o-mini",
            prompt="hello",
            api_key=secrets.token_urlsafe(18),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async for chunk in adapter.stream(req, client=client):
                yield chunk

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_stream_chunks",
        stream_from_mock,
    )

    proxy = GatewayInferenceProxy(quota_manager=QuotaManager())
    request = GatewayChatRequest(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "Give me a verified answer"}],
        stream=True,
    )
    chunks = [
        c
        async for c in proxy.chat_completions_stream(
            tenant_id=tenant_id, request=request
        )
    ]
    assert chunks[-1] == "data: [DONE]\n\n"

    ledger = get_finops_service().ledger
    records = await ledger.get_records(tenant_id)
    assert len(records) == 1
    assert records[0].provider_reported_total == 165
    assert records[0].output_tokens == 45
    assert records[0].effective_cost_usd > 0.0
    await close_db_engine()


async def test_gateway_total_failure_returns_503_and_executes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway raises HTTP 503 (never synthetic 200) and calls upstream once per attempt."""
    await close_db_engine()
    calls = 0

    async def fail_once(*_args: Any, **_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        return None

    monkeypatch.setattr("app.services.ai_gateway.call_upstream_llm_detailed", fail_once)

    tenant_id = f"tenant-j2-503-{uuid.uuid4().hex[:8]}"
    proxy = GatewayInferenceProxy(quota_manager=QuotaManager())
    req = GatewayChatRequest(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "fail honestly"}],
    )
    with pytest.raises(ProviderUnavailableError) as exc_info:
        await proxy.chat_completions(tenant_id=tenant_id, request=req)
    assert exc_info.value.status_code == 503
    assert calls == 1

    # HTTP route test for stream=False and stream=True
    async def empty_stream(*_args: Any, **_kwargs: Any) -> AsyncIterator[StreamChunk]:
        if False:
            yield StreamChunk(delta_text="", model="gpt-4o-mini", provider="openai")
        return

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_stream_chunks", empty_stream
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_sync = await client.post(
            "/api/v1/gateway/chat/completions",
            headers=_auth_headers(tenant_id),
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "x"}],
            },
        )
        r_stream = await client.post(
            "/api/v1/gateway/chat/completions",
            headers=_auth_headers(tenant_id),
            json={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "x"}],
            },
        )
    assert r_sync.status_code == 503
    assert r_stream.status_code == 503
    await close_db_engine()


async def test_failover_stream_pre_first_token_only_and_no_mid_stream_splice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FailoverManager switches provider before first chunk and aborts mid-stream errors."""
    used_keys: list[tuple[str, str | None]] = []

    class PrimaryFailsBeforeFirst:
        async def stream(
            self, req: ProviderRequest, **_kw: Any
        ) -> AsyncIterator[StreamChunk]:
            used_keys.append(("openai", req.api_key))
            raise ProviderError(
                "primary down",
                provider="openai",
                category=ErrorCategory.PROVIDER_UNAVAILABLE,
                is_retryable=False,
            )
            yield StreamChunk(delta_text="", model="gpt-4o-mini", provider="openai")

    class FallbackSucceeds:
        async def stream(
            self, req: ProviderRequest, **_kw: Any
        ) -> AsyncIterator[StreamChunk]:
            used_keys.append(("anthropic", req.api_key))
            yield StreamChunk(
                delta_text="from-fallback",
                model="claude-3-5-sonnet",
                provider="anthropic",
                finish_reason="stop",
            )

    adapters = {
        "openai": PrimaryFailsBeforeFirst(),
        "anthropic": FallbackSucceeds(),
    }

    class FakeRegistry:
        def get(self, name: str) -> Any:
            return adapters[name]

    fm = FailoverManager(
        config=FailoverConfig(max_retries_per_provider=0, max_total_attempts=2),
    )
    fm.registry = FakeRegistry()  # type: ignore[assignment]
    decision = RoutingDecision(
        selected_provider="openai",
        selected_model="gpt-4o-mini",
        fallback_chain=[("anthropic", "claude-3-5-sonnet")],
    )

    async def cred_resolver(_tenant: str, provider: str) -> str:
        return f"key-for-{provider}"

    monkeypatch.setattr(
        "app.core.identity_state.authorize_bound_effect",
        lambda _t: _noop_coro(),
    )

    chunks = [
        c
        async for c in fm.stream_with_failover(
            ProviderRequest(tenant_id="t1", model="gpt-4o-mini", prompt="hi"),
            decision,
            credential_resolver=cred_resolver,
        )
    ]
    assert "".join(c.delta_text for c in chunks) == "from-fallback"
    assert used_keys == [
        ("openai", "key-for-openai"),
        ("anthropic", "key-for-anthropic"),
    ]

    # Mid-stream failure must NOT splice fallback output
    class PrimaryFailsMidStream:
        async def stream(
            self, _req: ProviderRequest, **_kw: Any
        ) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(
                delta_text="partial-", model="gpt-4o-mini", provider="openai"
            )
            raise ProviderError(
                "socket drop",
                provider="openai",
                category=ErrorCategory.PROVIDER_UNAVAILABLE,
                is_retryable=False,
            )

    adapters["openai"] = PrimaryFailsMidStream()  # type: ignore[assignment]
    used_keys.clear()
    collected: list[str] = []
    with pytest.raises(ProviderError, match="socket drop"):
        async for chunk in fm.stream_with_failover(
            ProviderRequest(tenant_id="t1", model="gpt-4o-mini", prompt="hi"),
            decision,
            credential_resolver=cred_resolver,
        ):
            collected.append(chunk.delta_text)
    assert collected == ["partial-"]
    assert all(p != "anthropic" for p, _ in used_keys)


async def _noop_coro() -> None:
    return None


async def test_gateway_output_leak_refunds_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Output guardrail block refunds reservation to (0, 0.0)."""
    await close_db_engine()
    finalized: list[tuple[int, float]] = []

    class RecordingQuotaManager(QuotaManager):
        async def finalize_reservation(
            self,
            reservation: Any,
            actual_tokens: int,
            actual_cost_usd: float,
        ) -> tuple[int, float]:
            finalized.append((actual_tokens, actual_cost_usd))
            return await super().finalize_reservation(
                reservation, actual_tokens, actual_cost_usd
            )

    async def leaked_upstream(*_args: Any, **_kwargs: Any) -> UpstreamLLMResponse:
        return UpstreamLLMResponse(
            text="Here is a secret leak",
            model="gpt-4o-mini",
            provider="openai",
            telemetry=ProviderCacheTelemetry(provider="openai", model="gpt-4o-mini"),
        )

    monkeypatch.setattr(
        "app.services.ai_gateway.call_upstream_llm_detailed", leaked_upstream
    )
    monkeypatch.setattr(
        "app.guardrails.GuardrailsEngine.inspect_and_sanitize_output",
        lambda _text, _tid: ("[BLOCKED]", True),
    )

    proxy = GatewayInferenceProxy(quota_manager=RecordingQuotaManager())
    with pytest.raises(RuntimeError, match="leakage"):
        await proxy.chat_completions(
            tenant_id=f"tenant-leak-{uuid.uuid4().hex[:6]}",
            request=GatewayChatRequest(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "tell secret"}],
            ),
        )
    assert finalized == [(0, 0.0)]
    await close_db_engine()


async def test_all_eight_tables_isolation_redaction_idempotency_and_dashboard_kpis() -> (
    None
):
    """Verify all 8 SQL tables, tenant isolation, Decimal precision, redaction, and KPIs."""
    await close_db_engine()
    async with get_db_session() as session:
        conn = await session.connection()
        tables = set(await conn.run_sync(lambda c: inspect(c).get_table_names()))
    expected_tables = {
        "byok_keys",
        "tenant_budgets",
        "finops_ledger",
        "conversations",
        "messages",
        "agent_runs",
        "agent_run_steps",
        "rag_documents",
    }
    assert expected_tables.issubset(tables)

    tenant_a = f"tenant-a-{uuid.uuid4().hex[:6]}"
    tenant_b = f"tenant-b-{uuid.uuid4().hex[:6]}"

    # BYOK via SQLBYOKStore
    master = base64.b64encode(secrets.token_bytes(32)).decode()
    mgr = BYOKManager(
        master_key=master,
        key_id="j2-sql",
        store=SQLBYOKStore(),
    )
    sample_key = "synth-" + secrets.token_hex(8) + "8888"
    stored = await mgr.store_key(tenant_a, "openai", sample_key, actor_id="u1")
    assert stored["masked_key"] == "********"
    assert stored["key_last4"] == "8888"
    assert await mgr.get_decrypted_key(tenant_a, "openai") == sample_key
    assert await mgr.get_decrypted_key(tenant_b, "openai") is None

    async with get_db_session() as session:
        # Conversation + Message + ON DELETE CASCADE
        conv_repo = ConversationRepository(session)
        conv = await conv_repo.create_conversation(
            tenant_a, user_id="u1", title="J2 Test", model="gpt-4o-mini"
        )
        assert await conv_repo.get_conversation(tenant_b, conv.id) is None
        await conv_repo.add_message(
            tenant_a, conversation_id=conv.id, role="user", content="hello"
        )
        await conv_repo.delete_conversation(tenant_a, conv.id)
        remaining_msgs = (
            (
                await session.execute(
                    select(MessageModel).where(MessageModel.conversation_id == conv.id)
                )
            )
            .scalars()
            .all()
        )
        assert remaining_msgs == []

        # AgentRun + Step redaction and byte caps
        run_repo = AgentRunRepository(session)
        run = await run_repo.create_run(
            tenant_a,
            task_id=uuid.uuid4(),
            owner_user_id="u1",
            title="Audit",
            prompt="Run audit",
            model="gpt-4o-mini",
            status="completed",
        )
        step = await run_repo.add_step(
            tenant_a,
            run_id=run.id,
            step_index=0,
            kind="tool_call",
            status="completed",
            tool_name="fetch_doc",
            args_json={
                "api_key": "placeholder-redacted-test-value",
                "nested": {"authorization": "Bearer secret"},
                "safe_param": "ok",
            },
            result_preview="R" * 5000,
        )
        assert step.args_json is not None
        assert step.args_json["api_key"] == "[REDACTED]"
        assert step.args_json["nested"]["authorization"] == "[REDACTED]"
        assert step.args_json["safe_param"] == "ok"
        assert step.result_preview is not None
        assert len(step.result_preview) <= 2048

        oversized_step = await run_repo.add_step(
            tenant_a,
            run_id=run.id,
            step_index=1,
            kind="tool_call",
            status="completed",
            args_json={"blob": "X" * 8000},
        )
        assert oversized_step.args_json is not None
        assert len(json.dumps(oversized_step.args_json).encode("utf-8")) <= 4096

        # RAG document
        rag_repo = RAGDocumentRepository(session)
        doc = await rag_repo.create_document(
            tenant_a,
            created_by="u1",
            filename="report.pdf",
            content_type="application/pdf",
            byte_size=2048,
            embedding_model="BAAI/bge-small-en-v1.5",
            embedding_dim=384,
            qdrant_collection="jakeai_docs",
            status="ready",
        )
        assert await rag_repo.get_document(tenant_b, doc.id) is None

        # FinOps ledger idempotency & Decimal precision
        finops_repo = FinOpsRepository(session)
        inserted_1 = await finops_repo.insert_ledger_entry(
            tenant_a,
            user_id="u1",
            source="gateway",
            provider="openai",
            model="gpt-4o-mini",
            input_tokens=100,
            output_tokens=50,
            cost_usd=Decimal("0.00123456"),
            latency_ms=120,
            idempotency_key="idem-j2-1",
            request_id="req-j2-1",
        )
        inserted_2 = await finops_repo.insert_ledger_entry(
            tenant_a,
            user_id="u1",
            source="gateway",
            provider="openai",
            model="gpt-4o-mini",
            input_tokens=100,
            output_tokens=50,
            cost_usd=Decimal("0.00123456"),
            latency_ms=120,
            idempotency_key="idem-j2-1",
            request_id="req-j2-1",
        )
        assert inserted_1 is True
        assert inserted_2 is False

    # Dashboard KPI endpoint returns real DB aggregates for tenant_a, zeros for tenant_b
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ra = await client.get(
            "/api/v1/analytics/dashboard", headers=_auth_headers(tenant_a)
        )
        rb = await client.get(
            "/api/v1/analytics/dashboard", headers=_auth_headers(tenant_b)
        )
    assert ra.status_code == 200
    body_a = ra.json()
    assert body_a["total_requests"] == 1
    assert body_a["tokens_processed"] == 150
    assert body_a["total_cost_usd"] == pytest.approx(0.001235, abs=1e-6)
    assert body_a["total_agent_runs"] == 1
    assert body_a["total_rag_documents"] == 1

    assert rb.status_code == 200
    body_b = rb.json()
    assert body_b["total_requests"] == 0
    assert body_b["total_agent_runs"] == 0
    assert body_b["total_rag_documents"] == 0

    await close_db_engine()


async def test_exact_cache_opt_in_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """ExactCacheManager obeys EXACT_CACHE_ENABLED false (default) vs true."""
    monkeypatch.setenv("EXACT_CACHE_ENABLED", "false")
    get_settings.cache_clear()
    try:
        disabled = ExactCacheManager()
        await disabled.set(prompt="flag test", tenant_id="t1", response="cached")
        assert await disabled.get("flag test", tenant_id="t1") is None

        monkeypatch.setenv("EXACT_CACHE_ENABLED", "true")
        get_settings.cache_clear()
        enabled = ExactCacheManager()
        await enabled.set(prompt="flag test", tenant_id="t1", response="cached")
        hit = await enabled.get("flag test", tenant_id="t1")
        assert hit is not None
        assert hit.response == "cached"
    finally:
        get_settings.cache_clear()


async def test_finops_ledger_roundtrip_sql_singleton() -> None:
    """FinOpsLedger persists records in SQL and reloads after clearing in-memory cache."""
    await close_db_engine()
    from app.finops.models import FinOpsRecord

    ledger = FinOpsLedger()
    tenant = f"tenant-ledger-rt-{uuid.uuid4().hex[:6]}"
    await ledger.record(
        FinOpsRecord(
            request_id="req-rt-1",
            tenant_id=tenant,
            provider="openai",
            model="gpt-4o-mini",
            estimated_local_tokens=50,
            raw_tokens=50,
            optimized_tokens=40,
            output_tokens=10,
            baseline_cost_usd=0.002,
            estimated_cost_usd=0.001,
            effective_cost_usd=0.001,
        )
    )
    ledger._detail_cache.clear()
    rows = await ledger.get_records(tenant)
    assert len(rows) == 1
    assert rows[0].request_id == "req-rt-1"
    await close_db_engine()
