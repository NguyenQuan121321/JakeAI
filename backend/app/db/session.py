"""Async SQLAlchemy engine, Neon-safe pool configuration, and session lifecycle."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.base import Base

logger = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_engine_url: str | None = None
_engine_bound_loop: asyncio.AbstractEventLoop | None = None
_sqlite_schema_ready: bool = False
_sqlite_memory_lock: asyncio.Lock | None = None


def _get_sqlite_memory_lock() -> asyncio.Lock:
    """Return a lazily created lock bound to the active loop for in-memory SQLite."""
    global _sqlite_memory_lock
    if _sqlite_memory_lock is None:
        _sqlite_memory_lock = asyncio.Lock()
    return _sqlite_memory_lock


def normalize_database_url(url: str) -> str:
    """Normalize PostgreSQL URLs to use the asyncpg SQLAlchemy driver."""
    clean = url.strip()
    if clean.startswith("postgres://"):
        return "postgresql+asyncpg://" + clean[len("postgres://") :]
    if clean.startswith("postgresql://"):
        return "postgresql+asyncpg://" + clean[len("postgresql://") :]
    return clean


def is_in_memory_sqlite(url: str) -> bool:
    """Return True strictly for in-memory SQLite unit-test URLs."""
    normalized = url.strip().lower()
    return normalized.startswith("sqlite") and ":memory:" in normalized


def create_db_engine(database_url: str | None = None) -> AsyncEngine:
    """Create an async SQLAlchemy engine configured for Postgres or SQLite tests."""
    raw_url = database_url if database_url is not None else get_settings().DATABASE_URL
    url = normalize_database_url(raw_url)
    if not url:
        raise ValueError("DATABASE_URL must not be empty")

    if url.startswith("sqlite"):
        kwargs: dict[str, Any] = {
            "connect_args": {"check_same_thread": False},
        }
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
        engine = create_async_engine(url, **kwargs)

        @event.listens_for(engine.sync_engine, "connect")
        def _enable_sqlite_fks(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    # Neon / Supabase serverless PostgreSQL pool defaults from SPEC_DATABASE_DESIGN.md
    return create_async_engine(
        url,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=240,
        connect_args={"command_timeout": 15},
    )


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def get_engine() -> AsyncEngine:
    """Return the cached async engine bound to the current event loop and URL."""
    global \
        _engine, \
        _session_factory, \
        _engine_url, \
        _engine_bound_loop, \
        _sqlite_schema_ready, \
        _sqlite_memory_lock
    target_url = normalize_database_url(get_settings().DATABASE_URL)
    loop = _current_loop()
    loop_changed = (
        _engine_bound_loop is not None
        and loop is not None
        and _engine_bound_loop is not loop
    )
    url_changed = _engine_url is not None and _engine_url != target_url
    if _engine is None or url_changed or loop_changed:
        _engine = create_db_engine(target_url)
        _session_factory = async_sessionmaker(
            _engine, class_=AsyncSession, expire_on_commit=False
        )
        _engine_url = target_url
        _engine_bound_loop = loop
        _sqlite_schema_ready = False
        _sqlite_memory_lock = None
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the cached async session factory bound to the current engine."""
    get_engine()
    assert _session_factory is not None
    return _session_factory


async def _ensure_sqlite_memory_schema(engine: AsyncEngine) -> None:
    """Create tables ONLY for isolated in-memory SQLite unit tests.

    Production and PostgreSQL environments MUST run Alembic migrations explicitly.
    """
    global _sqlite_schema_ready
    if _sqlite_schema_ready:
        return
    if _engine_url is None or not is_in_memory_sqlite(_engine_url):
        return
    import app.db.models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _sqlite_schema_ready = True


@asynccontextmanager
async def get_db_session() -> AsyncIterator[AsyncSession]:
    """Yield an async SQLAlchemy session with commit/rollback lifecycle management."""
    engine = get_engine()
    if _engine_url is not None and is_in_memory_sqlite(_engine_url):
        # StaticPool shares one SQLite connection across coroutines; serialize access
        # strictly for in-memory SQLite tests. PostgreSQL runs lock-free on asyncpg.
        async with _get_sqlite_memory_lock():
            await _ensure_sqlite_memory_schema(engine)
            factory = get_session_factory()
            async with factory() as session:
                try:
                    yield session
                except Exception:
                    await session.rollback()
                    raise
        return
    await _ensure_sqlite_memory_schema(engine)
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def check_db_health() -> bool:
    """Execute a live SELECT 1 probe against the configured database."""
    try:
        async with get_db_session() as session:
            result = await session.execute(text("SELECT 1"))
            return result.scalar() == 1
    except Exception as exc:
        logger.debug("Database health probe failed: %s", type(exc).__name__)
        return False


async def close_db_engine() -> None:
    """Dispose the cached async engine and clear module references."""
    global \
        _engine, \
        _session_factory, \
        _engine_url, \
        _engine_bound_loop, \
        _sqlite_schema_ready, \
        _sqlite_memory_lock
    engine = _engine
    _engine = None
    _session_factory = None
    _engine_url = None
    _engine_bound_loop = None
    _sqlite_schema_ready = False
    _sqlite_memory_lock = None
    if engine is not None:
        with suppress(Exception):
            await engine.dispose()


def reset_db_engine() -> None:
    """Synchronously detach the cached engine handle (used by test teardown)."""
    global \
        _engine, \
        _session_factory, \
        _engine_url, \
        _engine_bound_loop, \
        _sqlite_schema_ready, \
        _sqlite_memory_lock
    _engine = None
    _session_factory = None
    _engine_url = None
    _engine_bound_loop = None
    _sqlite_schema_ready = False
    _sqlite_memory_lock = None
