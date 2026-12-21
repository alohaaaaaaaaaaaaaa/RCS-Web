"""审批 API（M4）：列出待审批、批准（触发发布）、驳回。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import ApprovalRequest, Map, MapVersion, User
from app.api.site_scope import local_map, local_site_id
from app.application.approvals.service import ApprovalError, ApprovalNotFound, ApprovalService
from app.application.audit.service import AuditService
from app.application.publish.service import PublishError, PublishService
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.rbac import require_permission
from app.core.security import CurrentUser

router = APIRouter(tags=["approvals"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class DecisionBody(BaseModel):
    reason: str = ""


@router.get("/approvals")
async def list_approvals(
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:publish"))],
    status: str = "pending",
    site_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    stmt = select(ApprovalRequest).where(ApprovalRequest.status == status)
    site_id = await local_site_id(session, expected=site_id)
    stmt = stmt.where(ApprovalRequest.site_id == site_id)
    rows = list((await session.execute(stmt)).scalars().all())
    out: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    for r in rows:
        requester = await session.get(User, r.requested_by)
        target_label = r.target_type
        target_name = ""
        target_revision: int | None = None
        action_label = r.action
        if r.target_type == "map_version":
            version = await session.get(MapVersion, r.target_id)
            if version is not None:
                map_row = await session.get(Map, version.map_id)
                if map_row is None or map_row.site_id != site_id:
                    continue
                target_name = map_row.name
                target_revision = version.revision
                target_label = f"{target_name or '地图'} · rev {version.revision}"
                action_label = "发布到现场"
        expires_at = r.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        out.append(
            {
                "id": str(r.id),
                "action": r.action,
                "action_label": action_label,
                "target_type": r.target_type,
                "target_id": str(r.target_id),
                "target_label": target_label,
                "target_name": target_name,
                "target_revision": target_revision,
                "status": r.status,
                "requested_by": str(r.requested_by),
                "requested_by_name": requester.username if requester else "—",
                "can_decide": r.requested_by != user.id and expires_at > now,
                "expired": expires_at <= now,
                "reason": r.reason,
                "created_at": r.created_at,
                "expires_at": r.expires_at,
            }
        )
    return out


async def _check_approval(session: AsyncSession, approval_id: uuid.UUID) -> None:
    req = await session.get(ApprovalRequest, approval_id)
    if req is None or req.site_id != await local_site_id(session):
        raise HTTPException(status_code=404, detail="审批不存在")
    if req.target_type == "map_version":
        version = await session.get(MapVersion, req.target_id)
        if version is not None:
            await local_map(session, version.map_id)


@router.post("/approvals/{approval_id}/approve")
async def approve(
    approval_id: uuid.UUID,
    body: DecisionBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:publish"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    # The decision, job and audit are one transaction. A failed precheck
    # leaves the request pending and never wakes the publisher.
    await _check_approval(session, approval_id)
    try:
        req = await ApprovalService(session).approve(
            approval_id, user.id, body.reason, commit=False
        )
    except ApprovalNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ApprovalError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if req.target_type != "map_version" or req.action != "map.publish":
        raise HTTPException(status_code=400, detail="不支持的审批动作")
    version = await session.get(MapVersion, req.target_id)
    if version is None:
        raise HTTPException(status_code=404, detail="目标版本不存在")
    try:
        job = await PublishService(session, gateway).create_job(
            version.id,
            strategy=req.payload.get("strategy", "static_window"),
            requested_by=req.requested_by,
            approved_by=user.id,
            commit=False,
        )
    except PublishError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    await AuditService(session).record(
        req.site_id,
        "approval.approved",
        req.target_type,
        str(req.target_id),
        actor=user.id,
        reason=f"{body.reason} (approval={req.id}, job={job.id})",
    )
    await session.commit()
    from app.application.publish.worker import notify_worker

    notify_worker()
    return {"approval_id": str(req.id), "state": req.status, "job_id": str(job.id)}


@router.post("/approvals/{approval_id}/reject")
async def reject(
    approval_id: uuid.UUID,
    body: DecisionBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:publish"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    await _check_approval(session, approval_id)
    try:
        req = await ApprovalService(session).reject(approval_id, user.id, body.reason, commit=False)
    except ApprovalNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ApprovalError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    await AuditService(session).record(
        req.site_id,
        "approval.rejected",
        req.target_type,
        str(req.target_id),
        actor=user.id,
        reason=body.reason,
    )
    await session.commit()
    return {"approval_id": str(req.id), "state": req.status}
