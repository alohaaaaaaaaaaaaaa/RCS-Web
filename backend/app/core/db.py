"""数据库基础设施：async engine + session 工厂。"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings

engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)
# The lock must survive business-session commits without borrowing a second
# slot from a potentially saturated request pool. SQLite uses in-process locks.
lock_engine = (
    create_async_engine(engine.url, pool_pre_ping=True)
    if engine.dialect.name == "postgresql"
    else engine
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
