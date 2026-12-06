"""One-off migration: move legacy data-URL basemaps into MinIO assets.

Usage (inside backend container):
    python scripts/migrate_basemaps.py

Idempotent: drafts without basemap.dataUrl are skipped.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.persistence.models import MapDraft
from app.application.assets.service import upload_basemap
from app.core.asset_store import get_asset_store
from app.core.db import SessionLocal

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("migrate_basemaps")


async def main() -> None:
    store = get_asset_store()
    migrated = 0
    failed = 0
    async with SessionLocal() as session:
        drafts = (await session.execute(select(MapDraft))).scalars().all()
        for draft in drafts:
            meta = dict(draft.editor_meta or {})
            bm = meta.get("basemap")
            if not isinstance(bm, dict) or not bm.get("dataUrl"):
                continue
            data_url = str(bm["dataUrl"])
            try:
                _, encoded = data_url.split(",", 1)
                data = base64.b64decode(encoded)
                asset = await upload_basemap(
                    session,
                    store,
                    map_id=draft.map_id,
                    draft_id=draft.id,
                    user_id=draft.updated_by or draft.locked_by,
                    data=data,
                )
            except Exception as e:  # noqa: BLE001
                failed += 1
                log.exception("draft %s basemap migration failed: %s", draft.id, e)
                continue

            next_bm = {k: v for k, v in bm.items() if k != "dataUrl"}
            next_bm.update(
                {
                    "assetId": str(asset.id),
                    "width": asset.width,
                    "height": asset.height,
                }
            )
            draft.editor_meta = {**meta, "basemap": next_bm}
            await session.commit()
            migrated += 1
            log.info("draft %s -> asset %s", draft.id, asset.id)

    log.info("done: migrated=%s failed=%s", migrated, failed)


if __name__ == "__main__":
    asyncio.run(main())
