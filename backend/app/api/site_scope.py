"""Bind site-mode API requests to the configured kernel's own business data."""

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map
from app.core.site_context import SiteResolutionError, resolve_site


async def local_site_id(
    session: AsyncSession, *, code: str | None = None, expected: uuid.UUID | None = None
) -> uuid.UUID:
    try:
        site = await resolve_site(session)
    except SiteResolutionError as exc:
        raise HTTPException(status_code=409, detail="无法确定当前现场，请检查 SITE_ID") from exc
    if (code is not None and site.code != code) or (expected is not None and expected != site.id):
        raise HTTPException(status_code=403, detail="只能操作当前现场的数据")
    return site.id


async def local_map(session: AsyncSession, map_id: uuid.UUID) -> Map:
    site_id = await local_site_id(session)
    row = await session.scalar(select(Map).where(Map.id == map_id, Map.site_id == site_id))
    if row is None:
        raise HTTPException(status_code=404, detail="地图不存在")
    return row
