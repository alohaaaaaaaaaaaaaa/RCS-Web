"""Coordinate full plant-model replacement and dispatch across BFF instances.

A dedicated transaction retains the lock across business-session commits.
Limit only acquisition time, never the work performed while holding the lock.
"""

from __future__ import annotations

import asyncio
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.adapters.persistence.models import OrderLedger, PublishJob
from app.core.site_context import SiteResolutionError, resolve_site_id

_LOCK_KEY = 0x5243534D
LOCK_WAIT_S = 5.0
INTERMEDIATE_STATES = ("QUIESCING", "PUBLISHING", "VERIFYING", "ROLLING_BACK")
_local_locks: weakref.WeakValueDictionary[uuid.UUID, asyncio.Lock] = weakref.WeakValueDictionary()
_local_writing: set[uuid.UUID] = set()


class ModelBusyError(RuntimeError):
    def __init__(self, detail: str = "现场模型正在变更或等待恢复，请确认发布状态后再试") -> None:
        super().__init__(detail)


def _lock_engine(session: AsyncSession) -> AsyncEngine | None:
    bind = session.bind
    if bind is None or bind.dialect.name != "postgresql":
        return None
    from app.core.db import engine, lock_engine

    bound_engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    # The application uses a separate pool so requests already holding a
    # business connection cannot exhaust the pool waiting for a second one.
    return lock_engine if bound_engine is engine else bound_engine


async def _check_gate(
    connection: AsyncSession | AsyncConnection,
    site_id: uuid.UUID,
    *,
    check_pending_orders: bool,
    allow_recovery: bool,
) -> None:
    if not allow_recovery and await connection.scalar(
        select(PublishJob.id)
        .where(PublishJob.site_id == site_id, PublishJob.state.in_(INTERMEDIATE_STATES))
        .limit(1)
    ):
        raise ModelBusyError()
    # A kernel that lost a request or restarted can report no orders even while
    # dispatch/withdrawal is unresolved. Keep reconciliation itself available.
    if check_pending_orders and await connection.scalar(
        select(OrderLedger.id)
        .where(
            OrderLedger.site_id == site_id,
            OrderLedger.state.in_(("RECONCILING", "WITHDRAWING")),
        )
        .limit(1)
    ):
        raise ModelBusyError("仍有订单等待确认建单或撤单，请先对账")


@asynccontextmanager
async def _model_lock(
    session: AsyncSession,
    *,
    writing: bool,
    allow_recovery: bool = False,
    confirming_orders: bool = False,
) -> AsyncIterator[None]:
    engine = _lock_engine(session)
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(LOCK_WAIT_S):
                site_id = await resolve_site_id(session)
                connection: AsyncConnection | AsyncSession
                if engine is not None:
                    connection = await stack.enter_async_context(engine.begin())
                    key = (site_id.int & ((1 << 63) - 1)) ^ _LOCK_KEY
                    if writing:
                        await connection.execute(
                            text("SELECT pg_advisory_xact_lock(:k)"), {"k": key}
                        )
                    elif not await connection.scalar(
                        text("SELECT pg_try_advisory_xact_lock_shared(:k)"), {"k": key}
                    ):
                        raise ModelBusyError()
                else:
                    if not writing and site_id in _local_writing:
                        raise ModelBusyError()
                    lock = _local_locks.setdefault(site_id, asyncio.Lock())
                    await stack.enter_async_context(lock)
                    connection = session
                    if writing:
                        _local_writing.add(site_id)
                        stack.callback(_local_writing.discard, site_id)
                await _check_gate(
                    connection,
                    site_id,
                    check_pending_orders=writing and not confirming_orders,
                    allow_recovery=allow_recovery,
                )
        except TimeoutError as exc:
            raise ModelBusyError("等待现场模型锁超时，请稍后重试") from exc
        except SiteResolutionError as exc:
            raise ModelBusyError(str(exc)) from exc
        yield


@asynccontextmanager
async def plant_model_write_lock(
    session: AsyncSession, *, allow_recovery: bool = False
) -> AsyncIterator[None]:
    """Serialize publishers and fleet changes, and drain in-flight submissions."""
    async with _model_lock(session, writing=True, allow_recovery=allow_recovery):
        yield


@asynccontextmanager
async def order_submission_lock(session: AsyncSession) -> AsyncIterator[None]:
    """Share the model with other dispatchers, fail fast if it is being replaced."""
    async with _model_lock(session, writing=False):
        yield


@asynccontextmanager
async def order_confirmation_lock(session: AsyncSession) -> AsyncIterator[None]:
    """Drain submissions and withdrawals, keeping pending confirmations accessible."""
    async with _model_lock(session, writing=True, confirming_orders=True):
        yield
