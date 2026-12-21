"""plantModel 写入互斥。

地图发布与车辆接入/移除都是"读整份模型 → 改 → 整份 PUT 回去"。
两个流程并发时后写者会覆盖前者的改动（车辆或地图丢一个）。
Postgres 用 session 级 advisory lock（跨 commit 持有）；SQLite/单测退回进程内 asyncio.Lock。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("rcsweb.model_lock")

_LOCK_KEY = 0x5243534D  # 'RCSM'，任意固定 32 位整数
_local_lock = asyncio.Lock()


@asynccontextmanager
async def plant_model_write_lock(session: AsyncSession) -> AsyncIterator[None]:
    bind = session.bind
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect == "postgresql":
        await session.execute(text("SELECT pg_advisory_lock(:k)"), {"k": _LOCK_KEY})
        try:
            yield
        finally:
            try:
                await session.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEY})
            except Exception:  # noqa: BLE001
                # 连接断了锁会随连接释放
                logger.warning("pg_advisory_unlock failed", exc_info=True)
    else:
        async with _local_lock:
            yield
