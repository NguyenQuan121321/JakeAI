"""BYOK ciphertext custody with atomic compare-and-swap over PostgreSQL or memory."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from app.db.repositories.byok_repo import BYOKRepository
from app.db.session import get_db_session


class BYOKError(ValueError):
    """Fixed public code, independent of dependency exception messages/secret values."""

    def __init__(self, code: str, status_code: int = 503) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


def _parse_datetime(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    if isinstance(raw, str) and raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def storage_key_for(tenant_id: str, provider: str) -> str:
    """Return canonical deterministic slot key for a tenant/provider pair."""
    return f"byok:v1:{hashlib.sha256(tenant_id.encode()).hexdigest()}:{provider}"


class MemoryStore:
    """Explicit development/test store, shared only when injected by its owner."""

    def __init__(self) -> None:
        self.records: dict[str, str] = {}
        self.lock = asyncio.Lock()

    def set_row_meta(self, key: str, meta: dict[str, Any]) -> None:
        """No-op metadata hook matching SQLBYOKStore interface."""
        _ = (key, meta)

    async def check(self, *, durable: bool = False) -> None:
        _ = durable

    async def get(self, key: str) -> str | None:
        return self.records.get(key)

    async def cas(self, key: str, expected: str | None, value: str | None) -> bool:
        async with self.lock:
            if self.records.get(key) != expected:
                return False
            if value is None:
                self.records.pop(key, None)
            else:
                self.records[key] = value
            return True

    async def scan(self, cursor: str, count: int) -> tuple[str, list[str]]:
        keys = sorted(self.records)
        start = int(cursor)
        end = start + count
        return (str(end) if end < len(keys) else "0", keys[start:end])


class SQLBYOKStore:
    """PostgreSQL-backed BYOK ciphertext store using byok_keys with atomic CAS."""

    def __init__(self) -> None:
        self._key_to_slot: dict[str, tuple[str, str]] = {}
        self._pending_meta: dict[str, dict[str, Any]] = {}

    def set_row_meta(self, key: str, meta: dict[str, Any]) -> None:
        """Stage non-secret column metadata for the upcoming CAS write."""
        self._pending_meta[key] = dict(meta)

    def _resolve_slot(self, key: str) -> tuple[str, str] | None:
        cached = self._key_to_slot.get(key)
        if cached is not None:
            return cached
        # Support unhashed test/legacy slot keys of shape byok:{tenant}:{provider}
        parts = key.split(":")
        if len(parts) == 3 and parts[0] == "byok" and parts[1] != "v1":
            return parts[1], parts[2]
        return None

    @staticmethod
    def _unpack_row(row: Any) -> str:
        """Reconstruct the AES-256-GCM JSON envelope from a byok_keys row."""
        if row.key_id == "__corrupt__":
            return bytes(row.ciphertext).decode("utf-8", errors="replace")
        packed_payload = base64.b64encode(
            bytes(row.nonce) + bytes(row.ciphertext)
        ).decode("ascii")
        envelope = {
            "version": 1,
            "kid": row.key_id,
            "tenant": row.tenant_id,
            "provider": row.provider,
            "revision": int(row.aad_revision),
            "payload": packed_payload,
        }
        return json.dumps(envelope, sort_keys=True, separators=(",", ":"))

    async def check(self, *, durable: bool = False) -> None:
        _ = durable
        try:
            async with get_db_session() as session:
                await session.execute(text("SELECT 1"))
        except Exception:
            raise BYOKError("BYOK_STORAGE_UNAVAILABLE") from None

    async def get(self, key: str) -> str | None:
        slot = self._resolve_slot(key)
        if slot is None:
            return None
        tenant_id, provider = slot
        try:
            async with get_db_session() as session:
                repo = BYOKRepository(session)
                row = await repo.get_key(tenant_id, provider)
            if row is None:
                return None
            return self._unpack_row(row)
        except BYOKError:
            raise
        except Exception:
            raise BYOKError("BYOK_STORAGE_UNAVAILABLE") from None

    async def get_meta(self, tenant_id: str, provider: str) -> dict[str, Any] | None:
        """Read non-secret column metadata directly from byok_keys."""
        try:
            async with get_db_session() as session:
                repo = BYOKRepository(session)
                row = await repo.get_key(tenant_id, provider)
            if row is None:
                return None
            return {
                "key_last4": row.key_last4,
                "status": row.status,
                "created_by": row.created_by,
                "created_at": row.created_at.isoformat(),
                "updated_at": row.updated_at.isoformat(),
                "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
            }
        except Exception:
            raise BYOKError("BYOK_STORAGE_UNAVAILABLE") from None

    async def cas(self, key: str, expected: str | None, value: str | None) -> bool:
        meta = self._pending_meta.pop(key, {})
        slot = self._resolve_slot(key)
        try:
            if value is None:
                if slot is None:
                    return False
                tenant_id, provider = slot
                expected_rev = self._extract_revision(expected)
                if expected_rev is None:
                    return False
                async with get_db_session() as session:
                    repo = BYOKRepository(session)
                    return await repo.delete_key_cas(
                        tenant_id,
                        provider=provider,
                        expected_revision=expected_rev,
                    )

            parsed_env = self._try_parse_envelope(value)
            if parsed_env is not None:
                tenant_id = str(parsed_env["tenant"])
                provider = str(parsed_env["provider"])
                key_id = str(parsed_env["kid"])
                revision = int(parsed_env["revision"])
                raw_payload = base64.b64decode(parsed_env["payload"], validate=True)
                nonce = raw_payload[:12]
                ciphertext = raw_payload[12:]
                self._key_to_slot[storage_key_for(tenant_id, provider)] = (
                    tenant_id,
                    provider,
                )
            else:
                if slot is None:
                    raise BYOKError("BYOK_RECORD_CORRUPT", 409)
                tenant_id, provider = slot
                key_id = "__corrupt__"
                revision = 1
                nonce = b"\x00" * 12
                ciphertext = value.encode("utf-8")

            now = datetime.now(UTC)
            status = str(meta.get("status") or "active")
            if status not in {"active", "revoked"}:
                status = "active"
            key_last4 = str(meta.get("key_last4") or "")[:8]
            created_by = str(meta.get("created_by") or "")[:64]
            created_at = _parse_datetime(meta.get("created_at")) or now
            updated_at = _parse_datetime(meta.get("updated_at")) or now
            revoked_at = _parse_datetime(meta.get("revoked_at"))
            if status == "revoked" and revoked_at is None:
                revoked_at = updated_at

            async with get_db_session() as session:
                repo = BYOKRepository(session)
                if expected is None:
                    return await repo.insert_key(
                        tenant_id,
                        provider=provider,
                        key_id=key_id,
                        ciphertext=ciphertext,
                        nonce=nonce,
                        aad_revision=revision,
                        key_last4=key_last4,
                        status=status,
                        created_by=created_by,
                        created_at=created_at,
                        updated_at=updated_at,
                        revoked_at=revoked_at,
                    )

                expected_rev = self._extract_revision(expected)
                if expected_rev is None:
                    return False
                if not meta:
                    # Preserve existing non-secret row columns during re-encryption
                    existing = await repo.get_key(tenant_id, provider)
                    if existing is None or int(existing.aad_revision) != expected_rev:
                        return False
                    status = existing.status
                    key_last4 = existing.key_last4
                    revoked_at = existing.revoked_at
                return await repo.update_key_cas(
                    tenant_id,
                    provider=provider,
                    expected_revision=expected_rev,
                    key_id=key_id,
                    ciphertext=ciphertext,
                    nonce=nonce,
                    new_revision=revision,
                    key_last4=key_last4,
                    status=status,
                    updated_at=updated_at,
                    revoked_at=revoked_at,
                )
        except BYOKError:
            raise
        except Exception:
            raise BYOKError("BYOK_STORAGE_UNAVAILABLE") from None

    async def scan(self, cursor: str, count: int) -> tuple[str, list[str]]:
        try:
            offset = max(0, int(cursor))
            batch_size = max(1, min(count, 1000))
            async with get_db_session() as session:
                repo = BYOKRepository(session)
                rows = await repo.scan_batch(offset=offset, limit=batch_size + 1)
            has_more = len(rows) > batch_size
            page = rows[:batch_size]
            keys: list[str] = []
            for row in page:
                slot_key = storage_key_for(row.tenant_id, row.provider)
                self._key_to_slot[slot_key] = (row.tenant_id, row.provider)
                keys.append(slot_key)
            next_cursor = str(offset + len(page)) if has_more else "0"
            return next_cursor, keys
        except Exception:
            raise BYOKError("BYOK_STORAGE_UNAVAILABLE") from None

    @staticmethod
    def _try_parse_envelope(raw: str) -> dict[str, Any] | None:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        required = {"version", "kid", "tenant", "provider", "revision", "payload"}
        if set(data) != required or data.get("version") != 1:
            return None
        return data

    @classmethod
    def _extract_revision(cls, raw: str | None) -> int | None:
        if raw is None:
            return None
        parsed = cls._try_parse_envelope(raw)
        if parsed is None:
            return 1
        rev = parsed.get("revision")
        return int(rev) if type(rev) is int and rev >= 1 else None
