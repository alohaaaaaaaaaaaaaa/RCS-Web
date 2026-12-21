"""Coordinate full plant-model replacement and dispatch across BFF instances.

The business session commits at each stage. A separate connection holds a
transaction-scoped PostgreSQL advisory lock until the whole operation ends.
This also releases the lock on rollback, cancellation or connection loss.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.adapters.persistence.models import PublishJob

_LOCK_KEY = 0x5243534D  # 'RCSM'
_local_lock = asyncio.Lock()
_local_writing = False


class ModelBusyError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("现场模型正在变更或等待恢复，请确认发布状态后再试")


def _lock_engine(session: AsyncSession) -> AsyncEngine | None:
    bind = session.bind
    if bind is None or bind.dialect.name != "postgresql":
        return None
    from app.core.db import engine, lock_engine

    bound_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    # The application uses a separate pool so requests already holding a
    # business connection cannot exhaust the pool waiting for a second one.
    return lock_engine if bound_engine is engine else bound_engine


@asynccontextmanager
async def plant_model_write_lock(
    session: AsyncSession, *, allow_recovery: bool = False
) -> AsyncIterator[None]:
    """Serialize publishers and fleet changes, and drain in-flight submissions."""
    engine = _lock_engine(session)
    if engine is not None:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_KEY})
            if not allow_recovery:
                await _check_recovery(conn)
            yield
        return

    global _local_writing
    async with _local_lock:
        if not allow_recovery:
            await _check_recovery(session)
        _local_writing = True
        try:
            yield
        finally:
            _local_writing = False


async def _check_recovery(connection: AsyncSession | AsyncConnection) -> None:
    # After a process crash the database releases the lock immediately, but
    # a publisher may still need to verify the kernel or roll back its model.
    pending = await connection.scalar(
        select(PublishJob.id)
        .where(PublishJob.state.in_(("QUIESCING", "PUBLISHING", "VERIFYING", "ROLLING_BACK")))
        .limit(1)
    )
    if pending is not None:
        raise ModelBusyError()


@asynccontextmanager
async def order_submission_lock(session: AsyncSession) -> AsyncIterator[None]:
    """Share the model with other dispatchers, fail fast if it is being replaced."""
    engine = _lock_engine(session)
    if engine is not None:
        async with engine.begin() as conn:
            acquired = await conn.scalar(
                text("SELECT pg_try_advisory_xact_lock_shared(:k)"), {"k": _LOCK_KEY}
            )
            if not acquired:
                raise ModelBusyError()
            await _check_recovery(conn)
            yield
        return

    if _local_writing:
        raise ModelBusyError()
    async with _local_lock:
        await _check_recovery(session)
        yield
