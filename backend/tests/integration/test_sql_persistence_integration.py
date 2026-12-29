"""Real PostgreSQL 16 + Redis 7 persistence integration tests for Phase J2.

Skips cleanly on developer machines without a live PostgreSQL DATABASE_URL.
In GitHub Actions CI (`backend-integration-real-services`), runs against real
`postgres:16-alpine` and `redis:7-alpine` after Alembic migrations.
"""

from __future__ import annotations

import base64
import os
import secrets
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select, text

from app.core.byok import BYOKManager
from app.core.byok_storage import SQLBYOKStore
from app.core.config import get_settings
from app.db.models import MessageModel
from app.db.repositories.agent_run_repo import AgentRunRepository
from app.db.repositories.conversation_repo import ConversationRepository
from app.db.repositories.finops_repo import FinOpsRepository
from app.db.repositories.rag_document_repo import RAGDocumentRepository
from app.db.session import close_db_engine, get_db_session
from app.finops.budget import FinOpsBudgetManager
from app.finops.ledger import FinOpsLedger
from app.finops.models import FinOpsRecord
from app.main import app
from tests.fixtures.auth import FULL_TEST_PERMISSIONS, create_test_jwt, subject_id

pytestmark = pytest.mark.integration


def _postgres_url() -> str | None:
    url = os.getenv("DATABASE_URL", "")
    if url.startswith(("postgresql+asyncpg://", "postgresql://", "postgres://")):
        return url
    return None


@pytest.fixture(autouse=True)
async def _require_postgres() -> None:
    if _postgres_url() is None:
        pytest.skip(
            "PostgreSQL DATABASE_URL not configured (runs in CI real-services job)"
        )
    await close_db_engine()
    try:
        async with get_db_session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        pytest.skip(f"PostgreSQL unreachable: {exc}")


def _auth_headers(tenant_id: str) -> dict[str, str]:
    token = create_test_jwt(
        sub="ci-user",
        tenant_id=tenant_id,
        roles=["tenant_admin"],
        permissions=FULL_TEST_PERMISSIONS,
    )
    return {"Authorization": f"Bearer {token}"}


async def test_byok_persists_across_engine_restart_and_rotates_on_postgres() -> None:
    """BYOK key survives engine disposal, denies cross-tenant, and rotates cleanly."""
    pg_url = _postgres_url()
    assert pg_url is not None
    old_master = base64.b64encode(secrets.token_bytes(32)).decode()
    new_master = base64.b64encode(secrets.token_bytes(32)).decode()
    tenant_a = f"pg-byok-a-{uuid.uuid4().hex[:8]}"
    tenant_b = f"pg-byok-b-{uuid.uuid4().hex[:8]}"
    secret_val = "synth-" + secrets.token_hex(8) + "5544"

    mgr1 = BYOKManager(master_key=old_master, key_id="old", store=SQLBYOKStore())
    stored = await mgr1.store_key(tenant_a, "openai", secret_val, actor_id="owner-1")
    assert stored["masked_key"] == "********"
    assert stored["key_last4"] == "5544"

    # Simulate process restart: dispose SQLAlchemy engine & re-instantiate BYOKManager
    await close_db_engine()
    mgr2 = BYOKManager(
        master_key=new_master,
        key_id="new",
        previous_keys={"old": old_master},
        store=SQLBYOKStore(),
    )
    try:
        assert await mgr2.get_decrypted_key(tenant_a, "openai") == secret_val
        assert await mgr2.get_decrypted_key(tenant_b, "openai") is None

        report = await mgr2.reencrypt_batch("0", count=50)
        assert report["errors"] == {}

        mgr3 = BYOKManager(master_key=new_master, key_id="new", store=SQLBYOKStore())
        assert await mgr3.get_decrypted_key(tenant_a, "openai") == secret_val
    finally:
        await mgr2.delete_key(tenant_a, "openai")
        await close_db_engine()


async def test_finops_budget_and_ledger_survive_redis_flush_and_dedup() -> None:
    """Postgres remains source of truth after Redis FLUSHDB; ON CONFLICT prevents double-bill."""
    tenant = f"pg-finops-{uuid.uuid4().hex[:8]}"
    budget_mgr = FinOpsBudgetManager()
    await budget_mgr.set_budget(tenant, token_quota=250_000, dollar_budget_usd=12.5)

    ledger = FinOpsLedger()
    rec = FinOpsRecord(
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        tenant_id=tenant,
        provider="openai",
        model="gpt-4o-mini",
        estimated_local_tokens=500,
        raw_tokens=500,
        optimized_tokens=400,
        output_tokens=100,
        baseline_cost_usd=0.01,
        estimated_cost_usd=0.005,
        effective_cost_usd=0.005,
        metadata={"idempotency_key": f"idem-{uuid.uuid4().hex[:8]}"},
    )
    await ledger.record(rec)
    # Duplicate insert with same idempotency_key must not create a second ledger row
    async with get_db_session() as session:
        finops_repo = FinOpsRepository(session)
        dup = await finops_repo.insert_ledger_entry(
            tenant,
            user_id="ci-user",
            source="gateway",
            provider="openai",
            model="gpt-4o-mini",
            input_tokens=400,
            output_tokens=100,
            cost_usd=Decimal("0.005"),
            idempotency_key=f"fixed-idem-{tenant}",
            request_id=f"dup-req-{tenant}",
        )
        dup2 = await finops_repo.insert_ledger_entry(
            tenant,
            user_id="ci-user",
            source="gateway",
            provider="openai",
            model="gpt-4o-mini",
            input_tokens=400,
            output_tokens=100,
            cost_usd=Decimal("0.005"),
            idempotency_key=f"fixed-idem-{tenant}",
            request_id=f"dup-req-{tenant}",
        )
        assert dup is True
        assert dup2 is False

    # Flush Redis if reachable, then verify budget & ledger rebuild from PostgreSQL
    redis_url = get_settings().REDIS_URL
    try:
        import redis.asyncio as aioredis

        rc = aioredis.from_url(redis_url, socket_connect_timeout=1.0)
        try:
            await rc.flushdb()
        finally:
            await rc.aclose()
    except Exception:
        pass

    fresh_budget = FinOpsBudgetManager()
    assert await fresh_budget.get_token_quota(tenant) == 250_000
    assert await fresh_budget.get_tokens_used(tenant) >= 500
    rows = await FinOpsLedger().get_records(tenant)
    assert len(rows) == 2


async def test_all_eight_tables_postgres_roundtrip_and_dashboard_kpis() -> None:
    """Verify UUID/TIMESTAMPTZ/NUMERIC/JSONB/CASCADE and dashboard KPIs on Postgres 16."""
    tenant = f"pg-kpis-{uuid.uuid4().hex[:8]}"
    async with get_db_session() as session:
        conv_repo = ConversationRepository(session)
        conv = await conv_repo.create_conversation(
            tenant, user_id="ci-user", title="PG Thread", model="gpt-4o-mini"
        )
        await conv_repo.add_message(
            tenant,
            conversation_id=conv.id,
            role="assistant",
            content="hi",
            citations_json=[{"source": "doc-1"}],
            telemetry_json={"input_tokens": 10},
        )
        await conv_repo.delete_conversation(tenant, conv.id)
        msgs = (
            (
                await session.execute(
                    select(MessageModel).where(MessageModel.conversation_id == conv.id)
                )
            )
            .scalars()
            .all()
        )
        assert msgs == []

        run_repo = AgentRunRepository(session)
        run = await run_repo.create_run(
            tenant,
            task_id=uuid.uuid4(),
            owner_user_id="ci-user",
            title="PG Run",
            prompt="check",
            model="gpt-4o-mini",
            status="completed",
        )
        await run_repo.add_step(
            tenant,
            run_id=run.id,
            step_index=0,
            kind="tool_call",
            status="completed",
            args_json={"secret_token": "never-store"},
            result_preview="ok",
        )

        rag_repo = RAGDocumentRepository(session)
        await rag_repo.create_document(
            tenant,
            created_by="ci-user",
            filename="policy.pdf",
            content_type="application/pdf",
            byte_size=1024,
            embedding_model="BAAI/bge-small-en-v1.5",
            embedding_dim=384,
            qdrant_collection="jakeai_docs",
            status="ready",
        )

        finops_repo = FinOpsRepository(session)
        await finops_repo.insert_ledger_entry(
            tenant,
            user_id="ci-user",
            source="gateway",
            provider="openai",
            model="gpt-4o-mini",
            input_tokens=300,
            output_tokens=100,
            cost_usd=Decimal("0.00450000"),
            latency_ms=250,
            idempotency_key=f"kpi-{tenant}",
            request_id=f"kpi-req-{tenant}",
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/v1/analytics/dashboard", headers=_auth_headers(tenant)
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_requests"] == 1
    assert data["tokens_processed"] == 400
    assert data["total_cost_usd"] == pytest.approx(0.0045, abs=1e-6)
    assert data["total_agent_runs"] == 1
    assert data["total_rag_documents"] == 1


async def test_j3_agent_runs_and_conversations_restart_and_owner_isolation() -> None:
    """Verify agent runs and conversations survive engine restart and enforce owner/tenant isolation."""
    tenant_a = f"pg-j3-a-{uuid.uuid4().hex[:8]}"
    tenant_b = f"pg-j3-b-{uuid.uuid4().hex[:8]}"
    conv_id = uuid.uuid4()
    task_id = uuid.uuid4()

    owner_id = subject_id("owner-1")
    async with get_db_session() as session:
        conv_repo = ConversationRepository(session)
        await conv_repo.create_conversation(
            tenant_a,
            user_id=owner_id,
            title="Private Thread",
            model="gemini-1.5-flash",
            conversation_id=conv_id,
        )
        await conv_repo.add_message(
            tenant_a,
            conversation_id=conv_id,
            role="user",
            content="hello postgres",
        )
        run_repo = AgentRunRepository(session)
        run = await run_repo.create_run(
            tenant_a,
            task_id=task_id,
            owner_user_id=owner_id,
            title="Private Run",
            prompt="check isolation",
            model="gemini-1.5-flash",
            status="completed",
        )
        run_id = run.id

    # Simulate process restart
    await close_db_engine()

    owner_headers = {
        "Authorization": f"Bearer {create_test_jwt(sub='owner-1', tenant_id=tenant_a, roles=['tenant_admin'], permissions=FULL_TEST_PERMISSIONS)}"
    }
    peer_headers = {
        "Authorization": f"Bearer {create_test_jwt(sub='peer-2', tenant_id=tenant_a, roles=['tenant_admin'], permissions=FULL_TEST_PERMISSIONS)}"
    }
    foreign_headers = _auth_headers(tenant_b)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Owner sees both conversation and run after restart.
        r_convs = await client.get("/api/v1/conversations", headers=owner_headers)
        assert r_convs.status_code == 200
        assert any(c["id"] == str(conv_id) for c in r_convs.json()["items"])

        r_msgs = await client.get(
            f"/api/v1/conversations/{conv_id}/messages", headers=owner_headers
        )
        assert r_msgs.status_code == 200
        assert r_msgs.json()["items"][0]["content"] == "hello postgres"

        r_runs = await client.get("/api/v1/agent/runs", headers=owner_headers)
        assert r_runs.status_code == 200
        assert any(r["run_id"] == str(run_id) for r in r_runs.json()["items"])

        # Same-tenant non-owner and foreign tenant see nothing.
        r_peer_runs = await client.get("/api/v1/agent/runs", headers=peer_headers)
        assert r_peer_runs.status_code == 200
        assert not any(r["run_id"] == str(run_id) for r in r_peer_runs.json()["items"])
        r_peer_msgs = await client.get(
            f"/api/v1/conversations/{conv_id}/messages", headers=peer_headers
        )
        assert r_peer_msgs.status_code == 404

        r_foreign_runs = await client.get("/api/v1/agent/runs", headers=foreign_headers)
        assert r_foreign_runs.status_code == 200
        assert not any(
            r["run_id"] == str(run_id) for r in r_foreign_runs.json()["items"]
        )
        r_foreign_msgs = await client.get(
            f"/api/v1/conversations/{conv_id}/messages", headers=foreign_headers
        )
        assert r_foreign_msgs.status_code == 404
