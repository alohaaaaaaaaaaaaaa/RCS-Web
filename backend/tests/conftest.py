"""测试夹具：内存 SQLite + 共享连接（async）。"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.adapters.persistence.models import Base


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
