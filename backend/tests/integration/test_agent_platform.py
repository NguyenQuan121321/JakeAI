"""Integration tests for the Phase J3 Canonical AI Orchestrator HTTP endpoints.

Covers:
1. Task creation, retrieval, and cross-tenant isolation
2. Run creation (sync & async), status retrieval, and cooperative cancellation
3. Paginated GET /api/v1/agent/runs listing scoped by tenant and owner
4. SSE event streaming replay for terminal runs
5. Removal of superseded /approvals/pending and /metrics routes (404)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from fastapi import status

from app.orchestrator.models import RunStatus
from app.providers.base import ProviderCacheTelemetry, StreamChunk

if TYPE_CHECKING:
    from httpx import AsyncClient


def generate_agent_jwt(
    sub: str = "user-agent-tester",
    tenant_id: str = "tenant-agent-alpha",
    roles: list[str] | None = None,
    permissions: list[str] | None = None,
    expires_in: int = 900,
) -> str:
    from tests.fixtures.auth import FULL_TEST_PERMISSIONS
    from tests.fixtures.auth import create_test_jwt as v1_fixture_jwt

    return v1_fixture_jwt(
        sub=sub,
        tenant_id=tenant_id,
        roles=roles if roles is not None else ["tenant_admin"],
        permissions=permissions if permissions is not None else FULL_TEST_PERMISSIONS,
        expires_in=expires_in,
    )


def _mock_finish_stream(text: str = "Task achieved successfully."):
    async def _gen(**_kwargs: Any):
        yield StreamChunk(
            delta_text=text,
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
                uncached_input_tokens=15,
                output_tokens=10,
            ),
        )

    return _gen


@pytest.mark.asyncio
async def test_api_create_task_and_get_task(async_client: AsyncClient) -> None:
    token = generate_agent_jwt(tenant_id="tenant-acme")
    headers = {"Authorization": f"Bearer {token}"}

    res = await async_client.post(
        "/api/v1/agent/tasks",
        json={"goal": "Build payment connector", "metadata": {"repo": "jakeai"}},
        headers=headers,
    )
    assert res.status_code == status.HTTP_201_CREATED
    data = res.json()
    task_id = data["task_id"]
    assert data["goal"] == "Build payment connector"
    assert data["tenant_id"] == "tenant-acme"

    res_get = await async_client.get(f"/api/v1/agent/tasks/{task_id}", headers=headers)
    assert res_get.status_code == status.HTTP_200_OK
    assert res_get.json()["task_id"] == task_id

    other_token = generate_agent_jwt(tenant_id="tenant-other")
    other_headers = {"Authorization": f"Bearer {other_token}"}
    res_forbidden = await async_client.get(
        f"/api/v1/agent/tasks/{task_id}", headers=other_headers
    )
    assert res_forbidden.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    )


@pytest.mark.asyncio
async def test_api_create_run_list_stream_and_cancel(async_client: AsyncClient) -> None:
    token = generate_agent_jwt(tenant_id="tenant-acme", sub="owner-1")
    headers = {"Authorization": f"Bearer {token}"}

    task_res = await async_client.post(
        "/api/v1/agent/tasks",
        json={"goal": "Run analysis"},
        headers=headers,
    )
    assert task_res.status_code == status.HTTP_201_CREATED
    task_id = task_res.json()["task_id"]

    with patch(
        "app.orchestrator.engine.call_upstream_llm_stream_chunks",
        side_effect=_mock_finish_stream("Completed run output."),
    ):
        run_res = await async_client.post(
            f"/api/v1/agent/tasks/{task_id}/runs",
            json={"max_iterations": 5, "async_execution": False},
            headers=headers,
        )
    assert run_res.status_code == status.HTTP_201_CREATED
    run_id = run_res.json()["run_id"]

    res_status = await async_client.get(
        f"/api/v1/agent/tasks/{task_id}/runs/{run_id}",
        headers=headers,
    )
    assert res_status.status_code == status.HTTP_200_OK
    assert res_status.json()["run_id"] == run_id

    res_list = await async_client.get("/api/v1/agent/runs", headers=headers)
    assert res_list.status_code == status.HTTP_200_OK
    assert any(item["run_id"] == run_id for item in res_list.json()["items"])

    # Another user in the same tenant cannot see owner-1's run.
    peer_headers = {
        "Authorization": f"Bearer {generate_agent_jwt(tenant_id='tenant-acme', sub='peer-2')}"
    }
    peer_list = await async_client.get("/api/v1/agent/runs", headers=peer_headers)
    assert peer_list.status_code == status.HTTP_200_OK
    assert not any(item["run_id"] == run_id for item in peer_list.json()["items"])

    res_events = await async_client.get(
        f"/api/v1/agent/tasks/{task_id}/runs/{run_id}/events",
        headers=headers,
    )
    assert res_events.status_code == status.HTTP_200_OK
    assert "text/event-stream" in res_events.headers.get("content-type", "")
    assert "data:" in res_events.text

    res_cancel = await async_client.post(
        f"/api/v1/agent/tasks/{task_id}/runs/{run_id}/cancel",
        headers=headers,
    )
    assert res_cancel.status_code == status.HTTP_200_OK
    status_after_cancel = res_cancel.json()["status"]
    if RunStatus(status_after_cancel).is_terminal:
        res_after = await async_client.get(
            f"/api/v1/agent/tasks/{task_id}/runs/{run_id}",
            headers=headers,
        )
        assert res_after.status_code == status.HTTP_200_OK
        assert res_after.json()["status"] == status_after_cancel
    else:
        assert status_after_cancel == RunStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_api_removed_approvals_and_metrics_return_404(
    async_client: AsyncClient,
) -> None:
    token = generate_agent_jwt(tenant_id="tenant-acme")
    headers = {"Authorization": f"Bearer {token}"}

    res_appr = await async_client.get(
        "/api/v1/agent/approvals/pending", headers=headers
    )
    assert res_appr.status_code == status.HTTP_404_NOT_FOUND

    res_metrics = await async_client.get("/api/v1/agent/metrics", headers=headers)
    assert res_metrics.status_code == status.HTTP_404_NOT_FOUND
