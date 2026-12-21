"""Orphaned basemap asset garbage collection."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.persistence.models import MapAsset, MapAssetRef
from app.core.asset_store import AssetStore

logger = logging.getLogger("rcsweb.assets.gc")


async def find_orphan_assets(
    session: AsyncSession,
    *,
    older_than: datetime,
    limit: int = 200,
) -> list[MapAsset]:
    """Assets with no draft reference and older than the safety window."""
    stmt = (
        select(MapAsset)
        .where(
            ~exists().where(MapAssetRef.asset_id == MapAsset.id),
            MapAsset.created_at < older_than,
        )
        .order_by(MapAsset.created_at)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def gc_orphan_assets(
    session: AsyncSession,
    store: AssetStore,
    *,
    older_than_hours: int = 168,
    limit: int = 200,
    dry_run: bool = False,
) -> tuple[list[MapAsset], int]:
    cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
    assets = await find_orphan_assets(session, older_than=cutoff, limit=limit)
    if dry_run:
        return assets, 0
    deleted = 0
    for asset in assets:
        try:
            await store.delete(asset.storage_key)
            await session.delete(asset)
            await session.commit()
            deleted += 1
        except Exception:
            await session.rollback()
            logger.warning("asset gc failed for %s", asset.id, exc_info=True)
    return assets, deleted


async def run_asset_gc(
    session_factory: async_sessionmaker[AsyncSession],
    store: AssetStore,
    stop: asyncio.Event,
    *,
    interval_s: int = 6 * 3600,
    older_than_hours: int = 168,
) -> None:
    """Small periodic GC; conservative age prevents racing draft saves."""
    while not stop.is_set():
        try:
            async with session_factory() as session:
                assets, deleted = await gc_orphan_assets(
                    session, store, older_than_hours=older_than_hours
                )
            if assets:
                logger.info(
                    "asset gc: candidates=%s deleted=%s", len(assets), deleted
                )
        except Exception:
            logger.warning("asset gc loop failed", exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
