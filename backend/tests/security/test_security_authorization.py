"""SEC-007: Authorization & RBAC runtime security regression suite (v1.0)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.core.context import TenantContext
from app.core.security import require_permissions
from app.orchestrator.tool_registry import ToolPolicyEngine
from app.orchestrator.tools import get_tool_registry


@pytest.mark.asyncio
async def test_authz_require_permissions_dependency_enforcement() -> None:
    checker = require_permissions("reports:export", "audit:review")

    unprivileged_ctx = TenantContext(
        tenant_id="tenant-sec-authz",
        user_id="user-viewer",
        roles=["viewer"],
        permissions=["reports:read"],
    )
    with pytest.raises(HTTPException) as exc_info:
        await checker(context=unprivileged_ctx)
    assert exc_info.value.status_code == 403

    partial_ctx = TenantContext(
        tenant_id="tenant-sec-authz",
        user_id="user-analyst",
        roles=["financial_analyst"],
        permissions=["reports:export"],
    )
    with pytest.raises(HTTPException) as exc_info:
        await checker(context=partial_ctx)
    assert exc_info.value.status_code == 403

    privileged_ctx = TenantContext(
        tenant_id="tenant-sec-authz",
        user_id="user-auditor",
        roles=["auditor"],
        permissions=["reports:export", "audit:review"],
    )
    res = await checker(context=privileged_ctx)
    assert res.user_id == "user-auditor"

    admin_ctx = TenantContext(
        tenant_id="tenant-sec-authz",
        user_id="user-admin",
        roles=["admin"],
        permissions=[],
    )
    with pytest.raises(HTTPException) as error:
        await checker(context=admin_ctx)
    assert error.value.status_code == 403


def test_tool_policy_exact_permissions_and_fail_closed() -> None:
    registry = get_tool_registry()
    empty_ctx = TenantContext(
        tenant_id="t1", user_id="u1", roles=["admin"], permissions=[]
    )
    for gated in ("rag_search", "finn_iam_profile", "finn_iam_sessions"):
        dec = ToolPolicyEngine.evaluate(registry.get(gated), {}, empty_ctx)
        assert dec.allowed is False
        assert "missing exact permissions" in dec.reason

    assert ToolPolicyEngine.evaluate(None, {}, empty_ctx).allowed is False
    assert (
        ToolPolicyEngine.evaluate(
            registry.get("calculator"), {"expression": "1+1"}, empty_ctx
        ).allowed
        is True
    )
    assert (
        ToolPolicyEngine.evaluate(registry.get("system_time"), {}, empty_ctx).allowed
        is True
    )
