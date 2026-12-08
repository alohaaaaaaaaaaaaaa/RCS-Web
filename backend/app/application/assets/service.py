"""Application service for content-addressed map assets (basemaps)."""

from __future__ import annotations

import hashlib
import io
import uuid
from typing import Any

from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import MapAsset, MapAssetRef
from app.core.asset_store import AssetStore, AssetStoreError
from app.core.config import get_settings


class AssetValidationError(ValueError):
    pass


ALLOWED_FORMATS: dict[str, tuple[str, str]] = {
    "PNG": ("image/png", "png"),
    "JPEG": ("image/jpeg", "jpg"),
    "WEBP": ("image/webp", "webp"),
}


def inspect_image(data: bytes) -> tuple[str, str, int, int]:
    if not data:
        raise AssetValidationError("底图文件为空")
    max_bytes = get_settings().basemap_max_bytes
    if len(data) > max_bytes:
        raise AssetValidationError(f"底图不能超过 {max_bytes // (1024 * 1024)} MB")
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise AssetValidationError("无法识别的图片文件，请上传 PNG、JPEG 或 WebP") from e
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = str(img.format or "").upper()
            width, height = img.size
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise AssetValidationError("无法读取图片尺寸") from e
    if fmt not in ALLOWED_FORMATS:
        raise AssetValidationError("只支持 PNG、JPEG、WebP 底图")
    if width < 16 or height < 16:
        raise AssetValidationError("底图尺寸太小")
    mime, ext = ALLOWED_FORMATS[fmt]
    return mime, ext, width, height


async def upload_basemap(
    session: AsyncSession,
    store: AssetStore,
    *,
    map_id: uuid.UUID,
    draft_id: uuid.UUID,
    user_id: uuid.UUID | None,
    data: bytes,
) -> MapAsset:
    mime, ext, width, height = inspect_image(data)
    sha = hashlib.sha256(data).hexdigest()
    asset = (
        await session.execute(select(MapAsset).where(MapAsset.sha256 == sha))
    ).scalar_one_or_none()
    if asset is None:
        key = f"basemap/{sha[:2]}/{sha}.{ext}"
        try:
            await store.put(key, data, mime)
        except AssetStoreError:
            raise
        asset = MapAsset(
            sha256=sha,
            mime=mime,
            width=width,
            height=height,
            size_bytes=len(data),
            storage_key=key,
            created_by=user_id,
        )
        session.add(asset)
        await session.flush()

    # 一个草稿只有一个底图引用；替换后旧资产交给后续 GC 处理。
    await session.execute(
        delete(MapAssetRef).where(
            MapAssetRef.draft_id == draft_id, MapAssetRef.kind == "basemap"
        )
    )
    session.add(
        MapAssetRef(
            asset_id=asset.id,
            map_id=map_id,
            draft_id=draft_id,
            kind="basemap",
        )
    )
    await session.commit()
    return asset


async def read_asset(store: AssetStore, asset: MapAsset) -> bytes:
    return await store.get(asset.storage_key)


def asset_payload(asset: MapAsset) -> dict[str, Any]:
    return {
        "asset_id": str(asset.id),
        "sha256": asset.sha256,
        "mime": asset.mime,
        "width": asset.width,
        "height": asset.height,
        "size_bytes": asset.size_bytes,
    }
