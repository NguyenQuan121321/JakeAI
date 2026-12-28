"""R-ARCH-01 — Canonical Authority regression suite (v1.0)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.llm_provider import resolve_provider_credentials

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent


def test_provider_credential_map_defined_once() -> None:
    authority_src = (BACKEND_DIR / "app/core/provider_credentials.py").read_text(
        encoding="utf-8"
    )
    assert authority_src.count("OPENROUTER_API_KEY") == 1
    for consumer in ("app/core/llm_provider.py", "app/routing/failover.py"):
        src = (BACKEND_DIR / consumer).read_text(encoding="utf-8")
        assert src.count("OPENROUTER_API_KEY") == 0, consumer


class _FakeByok:
    def __init__(self, key: str | None) -> None:
        self.key = key
        self.asked: list[tuple[str, str]] = []

    async def get_decrypted_key(self, tenant_id: str, provider: str) -> str | None:
        self.asked.append((tenant_id, provider))
        return self.key


class _FakeSettings:
    OPENAI_API_KEY = "platform-openai-key"


@pytest.mark.asyncio
async def test_credential_resolution_byok_first_then_platform() -> None:
    byok = _FakeByok("tenant-byok-key")
    assert (
        await resolve_provider_credentials(_FakeSettings(), byok, "t1", "openai")
        == "tenant-byok-key"
    )
    byok = _FakeByok(None)
    assert (
        await resolve_provider_credentials(_FakeSettings(), byok, "t1", "openai")
        == "platform-openai-key"
    )
    assert (
        await resolve_provider_credentials(_FakeSettings(), byok, "t1", "unknown")
        is None
    )


def test_settings_snapshot_unchanged_by_credential_refactor() -> None:
    from app.core.llm_provider import _PROVIDER_SETTINGS_KEYS

    assert set(_PROVIDER_SETTINGS_KEYS) == {
        "anthropic",
        "openai",
        "groq",
        "deepseek",
        "openrouter",
        "gemini",
    }
    assert get_settings() is not None
