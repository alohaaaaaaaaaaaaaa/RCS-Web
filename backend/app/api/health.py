"""健康检查。

/healthz  进程存活
/readyz   依赖就绪（DB / Redis / kernel），任一不可用返回 503
"""

from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings

router = APIRouter(tags=["health"])
settings = get_settings()
logger = logging.getLogger("rcsweb.health")


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "mode": settings.mode}


@router.get("/readyz")
async def readyz(response: Response) -> dict[str, object]:
    checks: dict[str, str] = {}

    # DB
    try:
        engine = create_async_engine(settings.database_url)
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        await engine.dispose()
        checks["postgres"] = "ok"
    except Exception as e:  # noqa: BLE001
        checks["postgres"] = f"fail: {type(e).__name__}"
        logger.warning("readyz postgres failed: %s", e)

    # Redis 目前只是预留依赖（arq/任务池尚未启用）。默认只报告状态，
    # 不让一个未部署的可选组件把整个实例标成 not_ready；需要严格检查时
    # 设置 REDIS_REQUIRED=true。
    if settings.redis_url:
        try:
            import redis.asyncio as aioredis

            r = aioredis.from_url(settings.redis_url)
            await r.ping()
            await r.aclose()
            checks["redis"] = "ok"
        except Exception as e:  # noqa: BLE001
            checks["redis"] = f"fail: {type(e).__name__}"
            logger.warning("readyz redis failed: %s", e)

    # 底图资产（生产开启 MINIO_REQUIRED=true 后，对象存储故障不能假装 ready）
    if settings.minio_required:
        try:
            from app.core.asset_store import get_asset_store

            await get_asset_store().ping()
            checks["minio"] = "ok"
        except Exception as e:  # noqa: BLE001
            checks["minio"] = f"fail: {type(e).__name__}"
            logger.warning("readyz minio failed: %s", e)

    # kernel（site 模式才要求；center 模式跳过）
    if settings.mode == "site":
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{settings.kernel_base_url}/kernel/version")
                checks["kernel"] = "ok" if resp.status_code == 200 else f"fail: {resp.status_code}"
        except Exception as e:  # noqa: BLE001
            checks["kernel"] = f"fail: {type(e).__name__}"
            logger.warning("readyz kernel failed: %s", e)

    failed = [
        k
        for k, v in checks.items()
        if not v.startswith("ok") and not (k == "redis" and not settings.redis_required)
    ]
    if failed:
        response.status_code = 503
        return {"status": "not_ready", "failed": failed, **checks}
    return {"status": "ready", **checks}
