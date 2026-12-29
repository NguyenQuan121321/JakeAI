"""Repository for encrypted BYOK provider credentials (byok_keys table)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.db.models import BYOKKeyModel

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class BYOKRepository:
    """Tenant-scoped SQL persistence for AES-256-GCM BYOK credentials."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_key(self, tenant_id: str, provider: str) -> BYOKKeyModel | None:
        """Fetch a single BYOK key row strictly scoped by tenant_id and provider."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = select(BYOKKeyModel).where(
            BYOKKeyModel.tenant_id == tenant_id,
            BYOKKeyModel.provider == provider,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_keys(self, tenant_id: str) -> list[BYOKKeyModel]:
        """List all BYOK key rows belonging to tenant_id."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = (
            select(BYOKKeyModel)
            .where(BYOKKeyModel.tenant_id == tenant_id)
            .order_by(BYOKKeyModel.provider.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def insert_key(
        self,
        tenant_id: str,
        *,
        provider: str,
        key_id: str,
        ciphertext: bytes,
        nonce: bytes,
        aad_revision: int,
        key_last4: str,
        status: str,
        created_by: str,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        revoked_at: datetime | None = None,
    ) -> bool:
        """Insert a new BYOK key row; return False on unique (tenant, provider) conflict."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        now = datetime.now(UTC)
        row = BYOKKeyModel(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            provider=provider,
            key_id=key_id,
            ciphertext=ciphertext,
            nonce=nonce,
            aad_revision=aad_revision,
            key_last4=key_last4,
            status=status,
            created_by=created_by,
            created_at=created_at or now,
            updated_at=updated_at or now,
            revoked_at=revoked_at,
        )
        self.session.add(row)
        try:
            await self.session.commit()
            return True
        except IntegrityError:
            await self.session.rollback()
            return False

    async def update_key_cas(
        self,
        tenant_id: str,
        *,
        provider: str,
        expected_revision: int,
        key_id: str,
        ciphertext: bytes,
        nonce: bytes,
        new_revision: int,
        key_last4: str,
        status: str,
        updated_at: datetime | None = None,
        revoked_at: datetime | None = None,
    ) -> bool:
        """Atomically update a BYOK key row if aad_revision matches expected_revision."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = (
            update(BYOKKeyModel)
            .where(
                BYOKKeyModel.tenant_id == tenant_id,
                BYOKKeyModel.provider == provider,
                BYOKKeyModel.aad_revision == expected_revision,
            )
            .values(
                key_id=key_id,
                ciphertext=ciphertext,
                nonce=nonce,
                aad_revision=new_revision,
                key_last4=key_last4,
                status=status,
                updated_at=updated_at or datetime.now(UTC),
                revoked_at=revoked_at,
            )
        )
        result: Any = await self.session.execute(stmt)
        await self.session.commit()
        return int(result.rowcount or 0) == 1

    async def delete_key_cas(
        self,
        tenant_id: str,
        *,
        provider: str,
        expected_revision: int,
    ) -> bool:
        """Atomically delete a BYOK key row if aad_revision matches expected_revision."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        stmt = delete(BYOKKeyModel).where(
            BYOKKeyModel.tenant_id == tenant_id,
            BYOKKeyModel.provider == provider,
            BYOKKeyModel.aad_revision == expected_revision,
        )
        result: Any = await self.session.execute(stmt)
        await self.session.commit()
        return int(result.rowcount or 0) == 1

    async def scan_batch(
        self,
        tenant_id: str | None = None,
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> list[BYOKKeyModel]:
        """Return a deterministic batch of BYOK rows for key re-encryption migrations."""
        stmt = select(BYOKKeyModel)
        if tenant_id is not None:
            stmt = stmt.where(BYOKKeyModel.tenant_id == tenant_id)
        stmt = (
            stmt.order_by(BYOKKeyModel.tenant_id.asc(), BYOKKeyModel.provider.asc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 1000)))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
