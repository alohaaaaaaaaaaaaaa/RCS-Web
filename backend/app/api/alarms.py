"""告警 API（M3）：列表 / 确认。"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Alarm, User
from app.api.site_scope import local_site_id
from app.application.alarms.service import AlarmService
from app.core.db import get_session
from app.core.rbac import require_permission
from app.core.security import CurrentUser
from app.core.site_context import (
    SiteResolutionError,
    resolve_site_id,
    resolve_site_or_none,
)

router = APIRouter(tags=["alarms"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def _site_id(session: AsyncSession) -> uuid.UUID:
    try:
        return await resolve_site_id(session)
    except SiteResolutionError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@router.get("/alarms")
async def list_alarms(
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("alarm:read"))],
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    site_id = await _site_id(session)
    rows = await AlarmService(session).list(site_id, status=status, limit=min(limit, 500))
    return [
        {
            "id": str(r.id),
            "severity": r.severity,
            "source": r.source,
            "code": r.code,
            "title": r.title,
            "detail": r.detail,
            "status": r.status,
            "created_at": r.created_at,
            "resolved_at": r.resolved_at,
        }
        for r in rows
    ]


@router.post("/alarms/{alarm_id}/ack")
async def ack_alarm(
    alarm_id: uuid.UUID,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("alarm:ack"))],
) -> dict[str, Any]:
    alarm = await session.get(Alarm, alarm_id)
    if alarm is None or alarm.site_id != await local_site_id(session):
        raise HTTPException(status_code=404, detail="告警不存在")
    row = await AlarmService(session).ack(alarm_id, user.id)
    if row is None:
        raise HTTPException(status_code=409, detail="告警不存在或已处理")

    from app.application.audit.service import AuditService

    site = await resolve_site_or_none(session)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "alarm.acked",
            "alarm",
            str(row.id),
            actor=user.id,
            after={"status": row.status},
        )
        await session.commit()
    return {"id": str(row.id), "status": row.status}
