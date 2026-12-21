"""地图与发布 API（蓝图 §7.1 的地图/发布子集）。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, MapDraft, MapVersion, PublishJob, Site, User
from app.api.site_scope import local_map, local_site_id
from app.application.maps.service import ConflictError, MapService
from app.application.plant_model.precheck import Issue, compile_model, precheck_model
from app.application.plant_model.publish_check import check_for_publish
from app.application.plant_model.reachability import analyze_map
from app.application.publish.service import PublishError, PublishService
from app.core.config import get_settings
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.rbac import require_permission
from app.core.security import CurrentUser

logger = logging.getLogger("rcsweb.api.maps")

router = APIRouter(tags=["maps"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class CreateMapBody(BaseModel):
    site_id: uuid.UUID
    code: str
    name: str


class DraftPayload(BaseModel):
    payload: dict[str, Any]


class SaveDraftBody(DraftPayload):
    editor_meta: dict[str, Any] = {}
    draft_id: uuid.UUID | None = None
    expected_lock_version: int | None = None


class SubmitDraftBody(BaseModel):
    draft_id: uuid.UUID
    expected_lock_version: int


class PublishBody(BaseModel):
    strategy: str = "static_window"


def _ensure_publishable_map(m: Map) -> None:
    if m.is_template:
        raise HTTPException(status_code=409, detail="内置地图模板只读，不能发布")


@router.post("/maps")
async def create_map(
    body: CreateMapBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:edit"))],
) -> dict[str, Any]:
    svc = MapService(session)
    await local_site_id(session, expected=body.site_id)
    m = await svc.create_map(body.site_id, body.code, body.name)

    from app.application.audit.service import AuditService

    site = await session.get(Site, body.site_id)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "map.created",
            "map",
            str(m.id),
            actor=user.id,
            after={"code": m.code, "name": m.name},
        )
        await session.commit()
    return {"id": str(m.id), "code": m.code, "name": m.name}


@router.get("/maps")
async def list_maps(
    site_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> list[dict[str, Any]]:
    svc = MapService(session)
    await local_site_id(session, expected=site_id)
    maps = await svc.list_maps(site_id)
    return [
        {
            "id": str(m.id),
            "code": m.code,
            "name": m.name,
            "status": m.status,
            "is_template": m.is_template,
        }
        for m in maps
    ]


@router.delete("/maps/{map_id}")
async def delete_map(
    map_id: uuid.UUID,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:edit"))],
) -> dict[str, Any]:
    """Hard-delete a map that is not currently deployed.

    History/audit for a live map must not be deleted; an ACTIVE or in-flight
    publish job therefore blocks deletion. Unpublished test maps are removed
    together with their drafts/versions/jobs so the picker stays clean.
    """
    m = await local_map(session, map_id)
    if m.is_template:
        raise HTTPException(status_code=409, detail="内置地图模板不能删除")
    busy_states = ("QUEUED", "QUIESCING", "PUBLISHING", "VERIFYING", "ROLLING_BACK", "ACTIVE")
    version_ids = select(MapVersion.id).where(MapVersion.map_id == map_id)
    active = (
        (
            await session.execute(
                select(PublishJob).where(
                    or_(
                        PublishJob.map_version_id.in_(version_ids),
                        PublishJob.rollback_to_version_id.in_(version_ids),
                    ),
                    PublishJob.state.in_(busy_states),
                )
            )
        )
        .scalars()
        .first()
    )
    if active is not None:
        raise HTTPException(
            status_code=409,
            detail=f"该地图当前处于 {active.state} 状态，不能删除",
        )

    from app.application.audit.service import AuditService

    await AuditService(session).record(
        m.site_id,
        "map.deleted",
        "map",
        str(map_id),
        actor=user.id,
        after={"code": m.code, "name": m.name},
    )
    version_ids = select(MapVersion.id).where(MapVersion.map_id == map_id)
    try:
        # 其他地图的发布任务可能把这张图的版本记为“回滚目标”；
        # 保留任务历史，但先断开这个引用，否则删除 map_version 会触发外键错误。
        await session.execute(
            update(PublishJob)
            .where(PublishJob.rollback_to_version_id.in_(version_ids))
            .values(rollback_to_version_id=None)
        )
        await session.execute(delete(PublishJob).where(PublishJob.map_version_id.in_(version_ids)))
        await session.execute(delete(MapVersion).where(MapVersion.map_id == map_id))
        await session.execute(delete(MapDraft).where(MapDraft.map_id == map_id))
        await session.delete(m)
        await session.commit()
    except IntegrityError as e:
        await session.rollback()
        logger.warning("delete map %s blocked by reference", map_id, exc_info=True)
        raise HTTPException(
            status_code=409,
            detail="这张地图仍被发布记录引用，暂时不能删除；请先清理对应的发布历史",
        ) from e
    return {"ok": True, "deleted": True}


@router.get("/maps/{map_id}/draft")
async def get_draft(
    map_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> dict[str, Any]:
    await local_map(session, map_id)
    svc = MapService(session)
    d = await svc.get_or_create_draft(map_id)
    return {
        "id": str(d.id),
        "map_id": str(d.map_id),
        "revision": d.revision,
        "state": d.state,
        "payload": d.payload,
        "editor_meta": d.editor_meta,
        "lock_version": d.lock_version,
    }


@router.put("/maps/{map_id}/draft")
async def save_draft(
    map_id: uuid.UUID,
    body: SaveDraftBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:edit"))],
) -> dict[str, Any]:
    await local_map(session, map_id)
    svc = MapService(session)
    try:
        draft = await svc.get_or_create_draft(map_id, body.draft_id)
        d = await svc.save_draft(
            draft.id, body.payload, body.editor_meta, body.expected_lock_version
        )
    except ConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PublishError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {
        "id": str(d.id),
        "revision": d.revision,
        "state": d.state,
        "lock_version": d.lock_version,
    }


def _check_result(issues: list[Issue]) -> dict[str, Any]:
    return {
        "issues": issues,
        "errors": sum(1 for i in issues if i["severity"] == "error"),
        "warnings": sum(1 for i in issues if i["severity"] == "warning"),
    }


@router.post("/maps/{map_id}/draft/publish-check")
async def check_publish_payload(
    map_id: uuid.UUID,
    body: DraftPayload,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> dict[str, Any]:
    """只检查编辑器传来的当前内容，包括未保存的编辑，不创建或修改草稿。"""
    await local_map(session, map_id)
    try:
        _, issues = await asyncio.to_thread(check_for_publish, body.payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _check_result(issues)


@router.post("/maps/{map_id}/draft/precheck")
async def precheck_draft(
    map_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> dict[str, Any]:
    await local_map(session, map_id)
    draft = await MapService(session).get_or_create_draft(map_id)
    try:
        compiled = compile_model(draft.payload or {})
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"草稿编译失败: {e}") from e
    return _check_result(precheck_model(compiled))


@router.post("/maps/{map_id}/route-check")
async def route_check(
    map_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> dict[str, Any]:
    """兼容旧版客户端，返回已保存草稿的逐项路线检查。"""
    await local_map(session, map_id)
    draft = await MapService(session).get_or_create_draft(map_id)
    try:
        compiled = compile_model(draft.payload or {})
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"草稿编译失败: {e}") from e
    return _check_result(analyze_map(compiled))


@router.post("/maps/{map_id}/draft/submit")
async def submit_draft(
    map_id: uuid.UUID,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:edit"))],
    body: SubmitDraftBody | None = None,
) -> dict[str, Any]:
    await local_map(session, map_id)
    svc = MapService(session)
    try:
        # Legacy clients may submit the latest draft without a request body.
        draft = await svc.get_or_create_draft(map_id, body.draft_id if body else None)
        version = await svc.submit_draft(
            draft.id, user.id, body.expected_lock_version if body else None, commit=False
        )
    except ConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PublishError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    from app.application.audit.service import AuditService

    map_row = await session.get(Map, version.map_id)
    if map_row is not None:
        await AuditService(session).record(
            map_row.site_id,
            "map.version_created",
            "map_version",
            str(version.id),
            actor=user.id,
            after={"revision": version.revision, "sha256": version.sha256},
        )
        await session.commit()
    return {
        "id": str(version.id),
        "revision": version.revision,
        "sha256": version.sha256,
    }


@router.get("/maps/{map_id}/versions")
async def list_versions(
    map_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> list[dict[str, Any]]:
    await local_map(session, map_id)
    svc = MapService(session)
    versions = await svc.list_versions(map_id)
    version_ids = [v.id for v in versions]
    active_ids: set[uuid.UUID] = set()
    if version_ids:
        active_ids = set(
            (
                await session.execute(
                    select(PublishJob.map_version_id)
                    .where(
                        PublishJob.map_version_id.in_(version_ids),
                        PublishJob.state == "ACTIVE",
                    )
                    .order_by(PublishJob.created_at.desc())
                )
            ).scalars()
        )
    return [
        {
            "id": str(v.id),
            "revision": v.revision,
            "sha256": v.sha256,
            "created_at": v.created_at,
            "active": v.id in active_ids,
        }
        for v in versions
    ]


@router.post("/versions/{version_id}/publish")
async def publish_version(
    version_id: uuid.UUID,
    body: PublishBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:publish"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    version = await session.get(MapVersion, version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="版本不存在")
    map_row = await local_map(session, version.map_id)
    _ensure_publishable_map(map_row)
    # 需要审批时：创建审批请求，等待审批后由 /approvals/{id}/approve 触发发布
    if get_settings().require_publish_approval:
        from app.application.approvals.service import ApprovalService
        from app.application.audit.service import AuditService

        # 审计先写（不提交），随审批请求的 commit 一并落库（ADR-005）
        audit_row = await AuditService(session).record(
            map_row.site_id,
            "publish.pending_approval",
            "map_version",
            str(version_id),
            actor=user.id,
        )
        req = await ApprovalService(session).request(
            map_row.site_id,
            "map.publish",
            "map_version",
            version_id,
            user.id,
            payload={"strategy": body.strategy},
            commit=False,
        )
        audit_row.reason = f"approval={req.id}"
        await session.commit()
        return {"approval_id": str(req.id), "state": "PENDING_APPROVAL"}

    try:
        from app.application.audit.service import AuditService

        svc = PublishService(session, gateway)
        # 审计先写（不提交），随 create_job 的 commit 一并落库（ADR-005）
        audit_row = await AuditService(session).record(
            map_row.site_id,
            "publish.requested",
            "map_version",
            str(version_id),
            actor=user.id,
        )
        job = await svc.create_job(
            version_id, strategy=body.strategy, requested_by=user.id, commit=False
        )
        audit_row.reason = f"job={job.id}"
        await session.commit()
    except PublishError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # 由持久化 worker 执行（租约队列；进程重启/多实例安全）
    from app.application.publish.worker import notify_worker

    notify_worker()
    return {"id": str(job.id), "state": job.state}


@router.get("/publishes/{job_id}")
async def get_publish(
    job_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> dict[str, Any]:
    job = await session.get(PublishJob, job_id)
    if job is None or job.site_id != await local_site_id(session):
        raise HTTPException(status_code=404, detail="发布任务不存在")
    return {
        "id": str(job.id),
        "state": job.state,
        "strategy": job.strategy,
        "error": job.error,
        "verify_result": job.verify_result,
        "rollback_to_version_id": str(job.rollback_to_version_id)
        if job.rollback_to_version_id
        else None,
        "updated_at": job.updated_at,
    }


@router.get("/versions/{version_id}")
async def get_version(
    version_id: uuid.UUID,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> dict[str, Any]:
    version = await session.get(MapVersion, version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="版本不存在")
    await local_map(session, version.map_id)
    return {
        "id": str(version.id),
        "revision": version.revision,
        "sha256": version.sha256,
        "precheck": version.precheck,
    }
