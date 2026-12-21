"""测试夹具：内存 SQLite + 共享连接（async）。"""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateSchema, DropSchema

from app.adapters.persistence.models import Base

# Run JWT tests with a fresh signing key, independent of the development default.
os.environ.setdefault("SECRET_KEY", secrets.token_hex(32))


@pytest_asyncio.fixture
async def db() -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    yield engine, Session
    await engine.dispose()


@pytest_asyncio.fixture
async def session(db) -> AsyncIterator[AsyncSession]:
    _, Session = db
    async with Session() as s:
        yield s


@pytest_asyncio.fixture
async def session_factory(db) -> async_sessionmaker[AsyncSession]:
    _, Session = db
    return Session


@pytest_asyncio.fixture
async def pg_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Dedicated schema per concurrency test. Never use the application's DATABASE_URL."""
    url = os.environ.get("RCS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set RCS_TEST_POSTGRES_URL to run the PostgreSQL suite")
    schema = f"rcs_test_{uuid.uuid4().hex}"
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        try:
            async with engine.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            await engine.dispose()
