"""Strict policy and real application route regressions; state transport is synthetic here.

The separate hosted rehearsal supplies actual Finn/MySQL/Redis/TLS evidence.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import UTC, datetime

import httpx
import jwt
import pytest
from fastapi import HTTPException

from app.core.config import Settings, get_settings
from app.core.identity import MANDATORY, configured_keys, verify_access
from app.core.identity_state import IdentityStateClient
from app.core.route_policy import policy_for
from app.main import create_application


@pytest.fixture
def policy(monkeypatch):
    for name, value in {
        "JWT_SECRET_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
        "JWT_KEY_ID": "sign-current",
        "JWT_ALGORITHM": "HS256",
        "JWT_ISSUER": "finnapigo",
        "JWT_AUDIENCE": "jakeai-service",
        "JWT_SECRET_PREVIOUS": "",
        "JWT_PREVIOUS_KEY_ID": "",
        "IDENTITY_STATE_URL": "https://identity.test/api/v1/identity/introspect",
        "IDENTITY_STATE_KEY_ID": "state-current",
        "IDENTITY_STATE_SECRET": base64.b64encode(secrets.token_bytes(32)).decode(),
        "ENVIRONMENT": "test",
        "BYOK_STORAGE_BACKEND": "memory",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


def claims(**changes):
    now = int(time.time())
    result = {
        "contract_ver": 1,
        "iss": "finnapigo",
        "aud": ["finnapigo-api", "jakeai-service"],
        "sub": "42",
        "uid": 42,
        "tid": "tenant-a",
        "type": "access",
        "iat": now,
        "nbf": now,
        "exp": now + 900,
        "sid": "session",
        "jti": "token",
        "pwdver": 0,
        "auth_epoch": 0,
        "perms": ["chat:read"],
    }
    return {**result, **changes}


def encode(policy, payload=None, header=None):
    return jwt.encode(
        payload or claims(),
        base64.b64decode(policy.JWT_SECRET_KEY),
        algorithm="HS256",
        headers=header or {"kid": policy.JWT_KEY_ID},
    )


def test_actual_finn_key_bytes_and_empty_grants(policy):
    assert verify_access(encode(policy, claims(perms=[])), policy)["perms"] == []
    wrong = jwt.encode(
        claims(),
        policy.JWT_SECRET_KEY,
        algorithm="HS256",
        headers={"kid": policy.JWT_KEY_ID},
    )
    with pytest.raises(jwt.PyJWTError):
        verify_access(wrong, policy)


@pytest.mark.parametrize("token", [None, {}, [], 42, True, b"opaque"])
def test_nontext_credential_is_a_denial(policy, token):
    from app.core.security import verify_finnapigo_jwt

    with pytest.raises(HTTPException) as denied:
        verify_finnapigo_jwt(token)
    assert denied.value.status_code == 401


def test_nested_json_cannot_escape_the_credential_denial_boundary(policy):
    from app.core.security import verify_finnapigo_jwt

    nested = '{"extension":' + "[" * 4000 + "0" + "]" * 4000 + "}"
    segments = encode(policy).split(".")
    segments[1] = jwt.utils.base64url_encode(nested.encode()).decode()
    token = ".".join(segments)
    assert len(token) < 12288
    with pytest.raises(HTTPException) as denied:
        verify_finnapigo_jwt(token)
    assert denied.value.status_code == 401


@pytest.mark.parametrize("name", sorted(MANDATORY))
@pytest.mark.parametrize("replacement", ["missing", None])
def test_every_mandatory_claim_is_explicit(policy, name, replacement):
    payload = claims()
    if replacement == "missing":
        del payload[name]
    else:
        payload[name] = replacement
    with pytest.raises((ValueError, TypeError, jwt.PyJWTError)):
        verify_access(encode(policy, payload), policy)


@pytest.mark.parametrize(
    "changes",
    [
        {"uid": True},
        {"uid": "42"},
        {"sub": 42},
        {"sub": "042"},
        {"pwdver": False},
        {"auth_epoch": -1},
        {"exp": 1.5},
        {"tid": " "},
        {"sid": ""},
        {"jti": None},
        {"perms": None},
        {"perms": "chat:read"},
        {"perms": [True]},
        {"role": ["admin"]},
        {"email": 5},
        {"iss": "FINNAPIGO"},
        {"contract_ver": 2},
        {"type": "service"},
        {"type": "sudo"},
        {"type": "mfa_pending"},
        {"type": "reset"},
        {"type": "email"},
        {"type": "refresh"},
        {"type": "obo"},
        {"aud": ["jakeai-service"]},
        {"aud": ["finnapigo-api", "jakeai-service", "attacker"]},
        {"aud": ["finnapigo-api", "jakeai-service", "jakeai-service"]},
        {"aud": "jakeai-service"},
        {"permissions": []},
        {"tenant_id": "tenant-a"},
        {"roles": []},
        {"scopes": []},
        {"id": "token"},
        {"UID": 42},
        {"ſub": "42"},  # noqa: RUF001 - deliberate Go/Python Unicode authority alias
    ],
)
def test_wrong_types_purpose_aliases_and_audiences(policy, changes):
    with pytest.raises((ValueError, TypeError, jwt.PyJWTError)):
        verify_access(encode(policy, claims(**changes)), policy)


@pytest.mark.parametrize(
    "header",
    [
        {},
        {"kid": "unknown"},
        {"kid": "sign-current", "jku": "https://attacker.test"},
        {"kid": "sign-current", "jwk": {}},
        {"kid": "sign-current", "b64": False},
        {"kid": "sign-current", "KID": "sign-current"},
    ],
)
def test_header_cannot_select_trust(policy, header):
    token = jwt.encode(
        claims(),
        base64.b64decode(policy.JWT_SECRET_KEY),
        algorithm="HS256",
        headers=header,
    )
    with pytest.raises((ValueError, jwt.PyJWTError)):
        verify_access(token, policy)


def test_duplicates_rejected_and_benign_extensions_preserved(policy):
    header = jwt.utils.base64url_encode(
        json.dumps({"alg": "HS256", "kid": policy.JWT_KEY_ID}).encode()
    )
    body = json.dumps(claims())[:-1] + ',"uid":42}'
    payload = jwt.utils.base64url_encode(body.encode())
    signing = header + b"." + payload
    signature = hmac.new(
        base64.b64decode(policy.JWT_SECRET_KEY), signing, hashlib.sha256
    ).digest()
    token = (signing + b"." + jwt.utils.base64url_encode(signature)).decode()
    with pytest.raises(ValueError):
        verify_access(token, policy)
    extension = claims(Extension="one", extension="two")
    assert verify_access(encode(policy, extension), policy)["Extension"] == "one"


def test_ttl_skew_and_immutable_retirement(policy, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now + 0.25)
    for payload in [
        claims(exp=now + 901),
        claims(iat=now + 31, nbf=now + 31),
        claims(nbf=now - 1),
        claims(exp=now),
        claims(exp=now - 31, iat=now - 900, nbf=now - 900),
    ]:
        with pytest.raises(ValueError):
            verify_access(encode(policy, payload), policy)

    def _rfc3339(ts: float) -> str:
        return datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    previous = base64.b64encode(secrets.token_bytes(32)).decode()
    rotated = policy.model_copy(
        update={
            "JWT_SECRET_PREVIOUS": previous,
            "JWT_PREVIOUS_KEY_ID": "old",
            "JWT_PREVIOUS_LAST_ISSUED_AT": _rfc3339(now - 929),
        }
    )
    assert "old" in configured_keys(rotated)
    retired = rotated.model_copy(
        update={"JWT_PREVIOUS_LAST_ISSUED_AT": _rfc3339(now - 930)}
    )
    assert "old" not in configured_keys(retired)
    recreated = Settings(
        _env_file=None,
        **retired.model_dump(),
        JWT_SECRET_KEY=policy.JWT_SECRET_KEY,
        JWT_SECRET_PREVIOUS=previous,
        IDENTITY_STATE_SECRET=policy.IDENTITY_STATE_SECRET,
    )
    assert "old" not in configured_keys(recreated)
    for bad_ts in (
        now - 10,
        datetime.fromtimestamp(now - 10, tz=UTC).isoformat(),
        _rfc3339(now + 60),
        "not-a-timestamp",
    ):
        invalid = rotated.model_copy(update={"JWT_PREVIOUS_LAST_ISSUED_AT": bad_ts})
        with pytest.raises(ValueError):
            configured_keys(invalid)


def state_response(payload, **changes):
    result = {
        k: payload[k]
        for k in ("contract_ver", "tid", "sub", "sid", "jti", "pwdver", "auth_epoch")
    }
    return {
        **result,
        "active": True,
        "checked_at": int(time.time()),
        "max_cache_seconds": 15,
        **changes,
    }


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("inactive", 401),
        ("service", 503),
        ("outage", 503),
        ("redirect", 503),
        ("foreign", 503),
        ("stale", 503),
        ("bool", 503),
        ("oversize", 503),
        ("inactive-number", 503),
        ("wrong-media-type", 503),
    ],
)
async def test_state_adapter_fails_closed(policy, fault, expected):
    payload = claims()
    adapter = IdentityStateClient(policy)
    await adapter.client.aclose()

    def response(request):
        assert request.headers["X-Service-Key-ID"] == policy.IDENTITY_STATE_KEY_ID
        assert (
            request.headers["Authorization"] == "Bearer " + policy.IDENTITY_STATE_SECRET
        )
        if fault == "inactive":
            return httpx.Response(401, json={"active": False})
        if fault == "inactive-number":
            return httpx.Response(401, json={"active": 0})
        if fault == "wrong-media-type":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/jsonp"},
                json=state_response(payload),
            )
        if fault == "service":
            return httpx.Response(401, json={"error": "invalid_service_credential"})
        if fault == "redirect":
            return httpx.Response(
                302, headers={"Location": "https://attacker.test"}, json={}
            )
        if fault == "outage":
            raise httpx.ConnectError("synthetic outage")
        if fault == "oversize":
            return httpx.Response(200, content=b"x" * 4097)
        changes = {
            "foreign": {"sub": "43"},
            "stale": {"checked_at": int(time.time()) - 16},
            "bool": {"pwdver": False},
        }[fault]
        return httpx.Response(200, json=state_response(payload, **changes))

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(response))
    with pytest.raises(HTTPException) as error:
        await adapter.check(encode(policy), payload)
    assert error.value.status_code == expected
    await adapter.close()


async def application(policy):
    app = create_application()
    adapter = IdentityStateClient(policy)
    await adapter.client.aclose()

    def response(request):
        payload = jwt.decode(
            json.loads(request.content)["token"], options={"verify_signature": False}
        )
        return httpx.Response(200, json=state_response(payload))

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(response))
    app.state.identity_client = adapter
    return app, adapter


async def test_every_actual_protected_route_denies_empty_grants(policy):
    app, adapter = await application(policy)
    total = 0
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path, operations in app.openapi()["paths"].items():
            for method in operations:
                rule = policy_for(method.upper(), path)
                assert rule is not None, (method, path)
                if not isinstance(rule, tuple):
                    continue
                total += 1
                url = (
                    path.replace("{task_id}", "00000000-0000-0000-0000-000000000001")
                    .replace("{run_id}", "00000000-0000-0000-0000-000000000002")
                    .replace(
                        "{conversation_id}", "00000000-0000-0000-0000-000000000003"
                    )
                    .replace("{doc_id}", "00000000-0000-0000-0000-000000000004")
                    .replace("{provider}", "openai")
                )
                for role in ("member", "operator", "admin", "tenant_admin", "approver"):
                    token = encode(policy, claims(perms=[], role=role))
                    response = await client.request(
                        method, url, headers={"Authorization": "Bearer " + token}
                    )
                    assert response.status_code == 403, (
                        method,
                        path,
                        role,
                        response.status_code,
                    )
    assert total >= 38
    await adapter.close()


@pytest.mark.parametrize("tenant", ["tenant-a", "tenant-b", "default"])
@pytest.mark.parametrize(
    "fault,expected", [("inactive", 401), ("stale", 503), ("outage", 503)]
)
async def test_every_protected_route_fails_before_effect_on_authority_loss(
    policy, tenant, fault, expected
):
    """Real application wiring, synthetic state transport; no actual-Finn claim."""
    from tests.fixtures.auth import FULL_TEST_PERMISSIONS

    app, adapter = await application(policy)
    await adapter.client.aclose()
    payload = claims(tid=tenant, perms=FULL_TEST_PERMISSIONS, role="tenant_admin")

    def response(request):
        if fault == "inactive":
            return httpx.Response(401, json={"active": False})
        if fault == "outage":
            raise httpx.ConnectError("synthetic state outage")
        return httpx.Response(
            200, json=state_response(payload, checked_at=int(time.time()) - 16)
        )

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(response))
    token = encode(policy, payload)
    checked = 0
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for path, operations in app.openapi()["paths"].items():
                for method in operations:
                    if not isinstance(policy_for(method.upper(), path), tuple):
                        continue
                    url = (
                        path.replace(
                            "{task_id}", "00000000-0000-0000-0000-000000000001"
                        )
                        .replace("{run_id}", "00000000-0000-0000-0000-000000000002")
                        .replace(
                            "{conversation_id}", "00000000-0000-0000-0000-000000000003"
                        )
                        .replace("{doc_id}", "00000000-0000-0000-0000-000000000004")
                        .replace("{provider}", "openai")
                    )
                    result = await client.request(
                        method, url, headers={"Authorization": "Bearer " + token}
                    )
                    assert result.status_code == expected, (method, path, fault, tenant)
                    checked += 1
        assert checked == 38
    finally:
        await adapter.close()


async def test_actual_owner_default_and_alias_paths(policy):
    app, adapter = await application(policy)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        token = encode(
            policy,
            claims(tid="default", perms=["agent:write", "agent:read", "chat:read"]),
        )
        headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": "attacker"}
        created = await client.post(
            "/api/v1/agent/tasks",
            json={"goal": "synthetic read-only task"},
            headers=headers,
        )
        assert created.status_code == 201
        task = created.json()
        assert task["tenant_id"] == "default" and task["user_id"] == "42"
        url = "/api/v1/agent/tasks/" + task["task_id"]
        assert (await client.get(url, headers=headers)).status_code == 200
        for changes in ({"sub": "43", "uid": 43}, {"tid": "tenant-b"}):
            foreign = (
                encode(policy, claims(tid="default", perms=["agent:read"], **changes))
                if "tid" not in changes
                else encode(policy, claims(perms=["agent:read"], **changes))
            )
            assert (
                await client.get(url, headers={"Authorization": "Bearer " + foreign})
            ).status_code == 404
        assert (await client.get("/v1/models", headers=headers)).status_code == 200
        assert (
            await client.get("/api/v1/gateway/models", headers=headers)
        ).status_code == 200
        assert (await client.get("/metrics", headers=headers)).status_code == 404
        assert (
            await client.post(
                "/internal/v1/coding/resume",
                json={"tenant_id": "attacker"},
                headers=headers,
            )
        ).status_code == 404
    await adapter.close()


async def test_agent_only_grants_reach_actual_dispatch_with_fresh_state(
    policy, monkeypatch
):
    """Replace only the external model adapter; retain route/runtime/failover authority."""
    from app.providers.base import (
        ModelCapabilityCatalog,
        ProviderCacheTelemetry,
        ProviderResponse,
    )
    from app.providers.registry import get_provider_registry

    calls = []

    class ProviderFixture:
        async def complete(self, request, client=None):
            calls.append(request.tenant_id)
            return ProviderResponse(
                text='{"action":"finish","output":"synthetic completion","thought":"done"}',
                model=request.model,
                provider="gemini",
                telemetry=ProviderCacheTelemetry(),
            )

        def capabilities(self, model):
            return ModelCapabilityCatalog.get(model)

    monkeypatch.setitem(get_provider_registry()._providers, "gemini", ProviderFixture())
    app, adapter = await application(policy)
    headers = {
        "Authorization": "Bearer "
        + encode(policy, claims(perms=["agent:write", "agent:read", "agent:execute"]))
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            task = await client.post(
                "/api/v1/agent/tasks",
                headers=headers,
                json={"goal": "synthetic completion"},
            )
            assert task.status_code == 201
            run = await client.post(
                f"/api/v1/agent/tasks/{task.json()['task_id']}/runs",
                headers=headers,
                json={"async_execution": False, "max_iterations": 2},
            )
            assert run.status_code == 201
            assert run.json()["status"] == "completed"
            assert run.json()["final_output"] == "synthetic completion"
            assert calls and set(calls) == {"tenant-a"}
    finally:
        await adapter.close()


@pytest.mark.parametrize("offset", [-14, 14])
async def test_state_adapter_accepts_clock_skew_within_15s(policy, offset):
    payload = claims()
    adapter = IdentityStateClient(policy)
    await adapter.client.aclose()
    adapter.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=state_response(payload, checked_at=int(time.time()) + offset),
            )
        )
    )
    await adapter.check(encode(policy, payload), payload)
    await adapter.close()


@pytest.mark.parametrize("offset", [-16, 16])
async def test_state_adapter_rejects_clock_skew_beyond_15s(policy, offset):
    payload = claims()
    adapter = IdentityStateClient(policy)
    await adapter.client.aclose()
    adapter.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=state_response(payload, checked_at=int(time.time()) + offset),
            )
        )
    )
    with pytest.raises(HTTPException) as error:
        await adapter.check(encode(policy, payload), payload)
    assert error.value.status_code == 503
    await adapter.close()


async def test_state_adapter_retries_once_on_connect_timeout_only(policy):
    payload = claims()
    adapter = IdentityStateClient(policy)
    await adapter.client.aclose()
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectTimeout("cold start connect timeout", request=request)
        return httpx.Response(200, json=state_response(payload))

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await adapter.check(encode(policy, payload), payload)
    assert attempts == 2

    # Double connect timeout fails closed with 503 after exactly 2 attempts.
    adapter._positive_cache.clear()
    attempts = 0

    def always_timeout(request):
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectTimeout("persistent timeout", request=request)

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(always_timeout))
    with pytest.raises(HTTPException) as error:
        await adapter.check(encode(policy, payload), payload)
    assert error.value.status_code == 503
    assert attempts == 2

    # Non-retryable statuses never retry.
    for status_code, body, expected in (
        (401, {"active": False}, 401),
        (403, {"error": "tenant_denied"}, 503),
        (429, {"error": "rate_limited"}, 503),
    ):
        adapter._positive_cache.clear()
        attempts = 0

        def non_retry(_request, sc=status_code, b=body):
            nonlocal attempts
            attempts += 1
            return httpx.Response(sc, json=b)

        adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(non_retry))
        with pytest.raises(HTTPException) as error:
            await adapter.check(encode(policy, payload), payload)
        assert error.value.status_code == expected
        assert attempts == 1
    await adapter.close()


async def test_state_adapter_bounded_positive_ttl_cache_and_fail_closed(
    policy, monkeypatch
):
    payload = claims()
    adapter = IdentityStateClient(policy)
    await adapter.client.aclose()
    calls = 0
    max_cache = 10

    def handler(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            200, json=state_response(payload, max_cache_seconds=max_cache)
        )

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fake_clock = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: fake_clock)

    token = encode(policy, payload)
    await adapter.check(token, payload)
    assert calls == 1
    # Cache hit within TTL.
    fake_clock = 105.0
    await adapter.check(token, payload)
    assert calls == 1

    # Different perms or auth_epoch bypasses cache.
    changed_perms = {**payload, "perms": ["chat:read", "rag:read"]}
    await adapter.check(encode(policy, changed_perms), changed_perms)
    assert calls == 2

    # Cache expiry re-queries and fails closed on error (never serves stale active).
    fake_clock = 111.0
    adapter.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(401, json={"active": False})
        )
    )
    with pytest.raises(HTTPException) as error:
        await adapter.check(token, payload)
    assert error.value.status_code == 401
    assert len(adapter._positive_cache) == 1

    # max_cache_seconds == 0 is not cached.
    max_cache = 0
    calls = 0
    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await adapter.check(token, payload)
    await adapter.check(token, payload)
    assert calls == 2

    # LRU cap stays bounded at 2048 entries.
    for i in range(2060):
        key = (f"jti-{i}", "tid", "sid", 0, 0, "perms")
        adapter._cache_set(key, 15)
    assert len(adapter._positive_cache) == 2048
    await adapter.close()


async def test_finops_write_enforced_by_exact_permission_not_role(policy):
    app, adapter = await application(policy)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Exact permission grants access regardless of informational role.
            ok_token = encode(policy, claims(perms=["finops:write"], role="user"))
            ok_resp = await client.post(
                "/api/v1/finops/budget",
                json={"token_quota": 2000000},
                headers={"Authorization": "Bearer " + ok_token},
            )
            assert ok_resp.status_code == 200

            # Legacy tenant_admin role without permission is denied.
            denied_token = encode(policy, claims(perms=[], role="tenant_admin"))
            denied_resp = await client.post(
                "/api/v1/finops/budget",
                json={"token_quota": 2000000},
                headers={"Authorization": "Bearer " + denied_token},
            )
            assert denied_resp.status_code == 403
    finally:
        await adapter.close()
