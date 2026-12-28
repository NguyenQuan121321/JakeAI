"""SQLAlchemy 2.x declarative base and portable cross-dialect column types."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Text, TypeDecorator
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Canonical SQLAlchemy declarative base for all JakeAI v1.0 tables."""


class UTCDateTime(TypeDecorator[datetime]):
    """Store UTC timestamps as TIMESTAMPTZ on PostgreSQL and UTC-aware on SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self,
        value: datetime | None,
        dialect: Any,  # noqa: ARG002
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError(
                "Naive datetime is forbidden; use timezone-aware UTC datetime"
            )
        return value.astimezone(UTC)

    def process_result_value(
        self,
        value: datetime | None,
        dialect: Any,  # noqa: ARG002
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


JSONBType = JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql")
