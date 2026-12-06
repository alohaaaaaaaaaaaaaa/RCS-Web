"""地图域服务：地图 CRUD、草稿保存、提交成版本（蓝图 §6.1 前半段）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, MapAsset, MapAssetRef, MapDraft, MapVersion
from app.application.plant_model.precheck import compile_model, precheck_model
from app.application.publish.service import PublishError, PublishService


class ConflictError(RuntimeError):
    """并发冲突（409）：草稿已被他人修改。"""


class MapService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_map(self, site_id: uuid.UUID, code: str, name: str) -> Map:
        m = Map(site_id=site_id, code=code, name=name)
        self._session.add(m)
        await self._session.commit()
        return m

    async def get_map(self, map_id: uuid.UUID) -> Map:
        m = await self._session.get(Map, map_id)
        if m is None:
            raise PublishError(f"map {map_id} 不存在")
        return m

    async def list_maps(self, site_id: uuid.UUID) -> list[Map]:
        return list(
            (
                await self._session.execute(
                    select(Map).where(
                        Map.site_id == site_id,
                        Map.status != "archived",
                    )
                )
            ).scalars()
        )

    async def get_or_create_draft(self, map_id: uuid.UUID) -> MapDraft:
        """取当前编辑草稿；没有（或已提交）则以下一修订号创建空草稿。"""
        latest = (
            await self._session.execute(
                select(MapDraft).where(MapDraft.map_id == map_id).order_by(MapDraft.revision.desc())
            )
        ).scalars().first()
        if latest and latest.state == "EDITING":
            return latest
        revision = (latest.revision + 1) if latest else 1
        # 提交后继续编辑：新草稿必须继承上一个草稿的内容，否则用户会看到空白地图。
        payload = dict(latest.payload) if latest and latest.payload else {}
        editor_meta = dict(latest.editor_meta) if latest and latest.editor_meta else {}
        draft = MapDraft(
            map_id=map_id,
            revision=revision,
            payload=payload,
            editor_meta=editor_meta,
            state="EDITING",
        )
        self._session.add(draft)
        await self._session.commit()
        return draft

    async def save_draft(
        self,
        draft_id: uuid.UUID,
        payload: dict,
        editor_meta: dict | None = None,
        expected_lock_version: int | None = None,
    ) -> MapDraft:
        """保存草稿（整体覆盖 + 乐观锁：expected_lock_version 不匹配则冲突）。"""
        draft = await self._session.get(MapDraft, draft_id)
        if draft is None:
            raise PublishError(f"draft {draft_id} 不存在")
        if draft.state != "EDITING":
            raise PublishError(f"draft {draft_id} 状态 {draft.state} 不可编辑")
        map_row = await self._session.get(Map, draft.map_id)
        if map_row is not None and map_row.is_template:
            raise PublishError("内置地图模板只读，不能修改")
        if expected_lock_version is not None and draft.lock_version != expected_lock_version:
            raise ConflictError(
                f"草稿已被他人修改（当前版本 {draft.lock_version}，"
                f"你基于 {expected_lock_version}）"
            )
        # 即时校验（编辑器侧已有同规则；这里是服务端兜底）
        issues = precheck_model(payload)
        if any(i["severity"] == "error" for i in issues):
            raise PublishError(f"校验失败: {[i['detail'] for i in issues]}")
        draft.payload = payload
        draft.editor_meta = editor_meta or {}
        await self._sync_basemap_ref(draft, draft.editor_meta)
        draft.updated_at = datetime.now(UTC)
        draft.lock_version = draft.lock_version + 1
        await self._session.commit()
        return draft

    async def _sync_basemap_ref(self, draft: MapDraft, meta: dict) -> None:
        """草稿保存时同步底图引用；图片本体只在 MinIO 存一份。"""
        await self._session.execute(
            delete(MapAssetRef).where(
                MapAssetRef.draft_id == draft.id, MapAssetRef.kind == "basemap"
            )
        )
        basemap = meta.get("basemap") if isinstance(meta, dict) else None
        if not isinstance(basemap, dict):
            return
        raw_id = basemap.get("assetId") or basemap.get("asset_id")
        if not raw_id:
            return
        try:
            asset_id = uuid.UUID(str(raw_id))
        except (TypeError, ValueError):
            return
        if await self._session.get(MapAsset, asset_id) is None:
            return
        self._session.add(
            MapAssetRef(
                asset_id=asset_id,
                map_id=draft.map_id,
                draft_id=draft.id,
                kind="basemap",
            )
        )

    async def submit_draft(self, draft_id: uuid.UUID, created_by: uuid.UUID) -> MapVersion:
        """提交草稿：编译成 kernel 模型 → 全量预检 → 快照为不可变版本。"""
        draft = await self._session.get(MapDraft, draft_id)
        if draft is None:
            raise PublishError(f"draft {draft_id} 不存在")
        map_row = await self._session.get(Map, draft.map_id)
        if map_row is not None and map_row.is_template:
            raise PublishError("内置地图模板只读，不能生成版本")
        compiled = compile_model(draft.payload)
        issues = precheck_model(compiled)
        if any(i["severity"] == "error" for i in issues):
            raise PublishError(f"预检失败: {[i['detail'] for i in issues]}")

        version = MapVersion(
            map_id=draft.map_id,
            revision=draft.revision,
            payload=compiled,
            sha256=PublishService.canonical_sha256(compiled),
            precheck={"issues": issues, "errors": 0},
            created_by=created_by,
        )
        self._session.add(version)
        draft.state = "SUBMITTED"
        await self._session.commit()
        return version

    async def list_versions(self, map_id: uuid.UUID) -> list[MapVersion]:
        return list(
            (
                await self._session.execute(
                    select(MapVersion)
                    .where(MapVersion.map_id == map_id)
                    .order_by(MapVersion.revision)
                )
            ).scalars()
        )
