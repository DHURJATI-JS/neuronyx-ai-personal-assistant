"""Async database engine, sessions, schema bootstrap and a per-request query counter.

The query counter powers the ``X-Nyx-Queries`` response header in dev/test mode,
which the test-suite uses to prove that list endpoints issue a constant number
of SQL statements no matter how many rows they return (no N+1).
"""

from __future__ import annotations

import contextvars
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from .config import get_settings
from .models import Base

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None

SCHEMA_LOCK = 0x4E5958  # "NYX": one process at a time creates / upgrades the schema

query_counter: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("nyx_query_counter", default=None)


def _count_query(*_args, **_kwargs) -> None:
    box = query_counter.get()
    if box is not None:
        box[0] += 1


def get_engine() -> AsyncEngine:
    global _engine, _sessionmaker
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_pool_size * 2,
            pool_pre_ping=True,
            pool_recycle=1800,
            echo=settings.db_echo,
        )
        event.listen(_engine.sync_engine, "before_cursor_execute", _count_query)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False, autoflush=False)
    return _engine


def sessionmaker() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _sessionmaker is not None
    return _sessionmaker


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Session for background code: commits on success, rolls back on error."""
    async with sessionmaker()() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency. Routes commit explicitly; anything left open is rolled back."""
    async with sessionmaker()() as session:
        try:
            yield session
        finally:
            if session.in_transaction():
                await session.rollback()


async def init_db() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK})  # app + extra workers may start together
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
        await conn.run_sync(_add_missing_indexes)


def _add_missing_columns(sync_conn) -> None:
    """Tiny forward migration: add columns that exist in the models but not yet in the database.

    ``create_all`` never alters existing tables, so upgrading an install that already has data would
    otherwise fail. New columns are added as NULLable (existing rows get NULL / the Python default on write).
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.schema import CreateColumn

    inspector = sa_inspect(sync_conn)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {col["name"] for col in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing or column.computed is not None:
                continue
            ddl = str(CreateColumn(column).compile(dialect=sync_conn.dialect))
            ddl = ddl.replace(" NOT NULL", "")
            sync_conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN IF NOT EXISTS {ddl}'))


def _add_missing_indexes(sync_conn) -> None:
    """The same for indexes: ``create_all`` only creates them together with a new table, so an install that already
    has data would never get the ones added later (and its lists would sort whole tables)."""
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.schema import CreateIndex

    inspector = sa_inspect(sync_conn)
    for table in Base.metadata.sorted_tables:
        existing = {index["name"] for index in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in existing:
                sync_conn.execute(CreateIndex(index, if_not_exists=True))


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
