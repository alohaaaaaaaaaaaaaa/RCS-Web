"""Public probes expose only a status. Dependency details require kernel:read."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text

from app.adapters.kernel_client.admission import check_admission
from app.adapters.kernel_client.pool import get_client
from app.adapters.persistence.models import User
from app.application.fleet.discovery import get_discovery
from app.core.asset_store import get_asset_store
from app.core.config import get_settings
from app.core.db import engine
from app.core.rate_limit import redis_client
from app.core.rbac import require_permission

router = APIRouter(tags=["health"])
settings = get_settings()
logger = logging.getLogger("rcsweb.health")


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "mode": settings.mode}


async def _postgres() -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _redis() -> None:
    if not settings.redis_url:
        raise ValueError("Redis is required")
    await redis_client().ping()


async def _minio() -> None:
    await get_asset_store().ping()


async def _kernel() -> None:
    headers = {"X-Api-Access-Key": settings.kernel_api_key} if settings.kernel_api_key else {}
    resp = await get_client().get(
        f"{settings.kernel_base_url.rstrip('/')}/kernel/version", headers=headers, timeout=2.0
    )
    resp.raise_for_status()


async def _admission() -> None:
    await check_admission(get_client(), settings.kernel_base_url, settings.kernel_api_key)


async def _probe(name: str, check: Callable[[], Awaitable[None]]) -> str:
    try:
        async with asyncio.timeout(2.5):
            await check()
        return "ok"
    except Exception as e:
        logger.debug("readyz %s failed: %s", name, type(e).__name__)
        return f"fail: {type(e).__name__}"


async def _readiness(response: Response, *, details: bool) -> dict[str, object]:
    checks: dict[str, Callable[[], Awaitable[None]]] = {"postgres": _postgres}
    redis_required = settings.redis_required or settings.login_rate_limit_redis
    if redis_required or (details and settings.redis_url):
        checks["redis"] = _redis
    if settings.minio_required:
        checks["minio"] = _minio
    if settings.mode == "site":
        checks["kernel"] = _kernel
        checks["admission"] = _admission
    values = await asyncio.gather(*(_probe(k, v) for k, v in checks.items()))
    results = dict(zip(checks, values, strict=True))
    if settings.mode == "site" and (settings.vda_discovery_enabled or settings.mqtt_required):
        discovery = get_discovery()
        results["mqtt"] = "ok" if discovery and discovery.connected else "disconnected"
    required = {"redis": redis_required, "mqtt": settings.mqtt_required}
    failed = [k for k, v in results.items() if v != "ok" and required.get(k, True)]
    response.headers["Cache-Control"] = "no-store"
    if failed:
        response.status_code = 503
    data: dict[str, object] = {"status": "not_ready" if failed else "ready"}
    if details:
        data.update(results, failed=failed)
    return data


@router.get("/readyz")
async def readyz(response: Response) -> dict[str, object]:
    return await _readiness(response, details=False)


@router.get("/readyz/details")
async def readyz_details(
    response: Response,
    _perm: Annotated[User, Depends(require_permission("kernel:read"))],
) -> dict[str, object]:
    return await _readiness(response, details=True)
