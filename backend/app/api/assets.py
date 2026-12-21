"""Basemap assets: upload once to MinIO, draft stores only the reference."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, MapAsset, MapAssetRef, User
from app.api.site_scope import local_map, local_site_id
from app.application.assets.service import (
    AssetValidationError,
    asset_payload,
    read_asset,
    upload_basemap,
)
from app.application.maps.service import MapService
from app.core.asset_store import AssetStore, AssetStoreError, get_asset_store
from app.core.config import get_settings
from app.core.db import get_session
from app.core.rbac import require_permission
from app.core.security import CurrentUser

router = APIRouter(tags=["assets"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]
StoreDep = Annotated[AssetStore, Depends(get_asset_store)]


@router.post("/maps/{map_id}/basemap")
async def upload_map_basemap(
    map_id: uuid.UUID,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:edit"))],
    store: StoreDep,
    file: Annotated[UploadFile, File()],
) -> dict[str, Any]:
    map_row = await local_map(session, map_id)
    if map_row.is_template:
        raise HTTPException(status_code=409, detail="内置地图模板只读，不能上传底图")
    max_bytes = get_settings().basemap_max_bytes
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"底图不能超过 {max_bytes // (1024 * 1024)} MB",
        )
    draft = await MapService(session).get_or_create_draft(map_id)
    try:
        asset = await upload_basemap(
            session,
            store,
            map_id=map_id,
            draft_id=draft.id,
            user_id=user.id,
            data=data,
        )
    except AssetValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except AssetStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return asset_payload(asset)


@router.get("/assets/{asset_id}/content")
async def get_asset_content(
    asset_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
    store: StoreDep,
) -> Response:
    site_id = await local_site_id(session)
    asset = await session.scalar(
        select(MapAsset).join(MapAssetRef, MapAssetRef.asset_id == MapAsset.id)
        .join(Map, Map.id == MapAssetRef.map_id)
        .where(MapAsset.id == asset_id, Map.site_id == site_id)
    )
    if asset is None:
        raise HTTPException(status_code=404, detail="底图不存在")
    try:
        data = await read_asset(store, asset)
    except AssetStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return Response(
        content=data,
        media_type=asset.mime,
        headers={
            "Cache-Control": "private, max-age=3600",
            "ETag": f'"{asset.sha256}"',
            "Content-Length": str(len(data)),
        },
    )


@router.delete("/assets/{asset_id}")
async def delete_unreferenced_asset(
    asset_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:edit"))],
    store: StoreDep,
) -> dict[str, Any]:
    """Only unreferenced assets may be deleted; referenced images are kept for drafts."""
    asset = await session.get(MapAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="底图不存在")
    ref = (
        await session.execute(
            select(MapAssetRef.id).where(MapAssetRef.asset_id == asset_id).limit(1)
        )
    ).first()
    if ref is not None:
        raise HTTPException(status_code=409, detail="这张底图仍被地图草稿引用")
    try:
        await store.delete(asset.storage_key)
    except AssetStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    await session.delete(asset)
    await session.commit()
    return {"ok": True, "deleted": True}
