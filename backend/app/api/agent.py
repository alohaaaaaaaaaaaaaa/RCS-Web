"""多现场 API（M5）：现场心跳上报 + 中心聚合视图。"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.application.sites.agent import mark_center_seen
from app.core.config import get_settings
from app.core.db import get_session
from app.core.rbac import require_permission
from app.core.security import CurrentUser

router = APIRouter(tags=["agent"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class HeartbeatBody(BaseModel):
    site_id: str
    site_code: str | None = None
    site_name: str | None = None
    seq: int = 0
    type: str = "heartbeat"
    payload: dict[str, Any] = {}


async def _ensure_site(
    session: AsyncSession, body: HeartbeatBody, site_id: uuid.UUID
) -> Site | None:
    """Find the center-side Site row; register a new spoke on first contact.

    Site agents keep their local Site UUID. On a standalone center database
    there is no row yet, so the first heartbeat (with code/name) creates it.
    If the code already exists with a different center UUID, use that row so
    later alarms keep a valid FK.
    """
    site = await session.get(Site, site_id)
    if site is not None:
        return site
    if not body.site_code:
        return None
    site = (
        await session.execute(select(Site).where(Site.code == body.site_code))
    ).scalars().first()
    if site is not None:
        return site
    site = Site(
        id=site_id,
        code=body.site_code,
        name=body.site_name or body.site_code,
        status="online",
    )
    session.add(site)
    await session.commit()
    return site


@router.post("/agent/heartbeat")
async def agent_heartbeat(
    body: HeartbeatBody,
    session: SessionDep,
    x_agent_token: str | None = Header(default=None),
) -> dict[str, Any]:
    settings = get_settings()
    if not x_agent_token or not secrets.compare_digest(
        x_agent_token.encode("utf-8"), settings.agent_token.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="invalid agent token")

    try:
        site_id = uuid.UUID(body.site_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="invalid site_id") from e

    center_site = await _ensure_site(session, body, site_id)
    if center_site is None:
        raise HTTPException(status_code=404, detail="site 未注册：心跳需携带 site_code")
    site_id = center_site.id

    # 告警聚合（M6）：现场告警事件 → 中心告警表
    if body.type == "alarm":
        from app.application.alarms.service import AlarmService

        payload = body.payload or {}
        svc = AlarmService(session)
        op = payload.get("op", "upsert")
        dedup_key = str((payload.get("detail") or {}).get("dedup_key") or "")
        if op == "resolve":
            await svc.resolve(
                site_id, source="site", code=payload.get("code") or "unknown",
                dedup_key=dedup_key, commit=True,
            )
        else:
            await svc.upsert(
                site_id,
                source="site",
                code=payload.get("code") or "unknown",
                title=payload.get("title") or payload.get("code") or "告警",
                severity=payload.get("severity") or "warning",
                detail={**(payload.get("detail") or {}), "dedup_key": dedup_key},
                dedup_key=dedup_key,
                commit=True,
            )
        return {"ok": True, "ack": body.seq}

    await mark_center_seen(session, center_site.id, body.payload.get("status", "online"))
    return {"ok": True, "ack": body.seq}


@router.get("/center/alarms")
async def center_alarms(
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("alarm:read"))],
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """中心聚合：各现场上报的告警。"""
    from app.adapters.persistence.models import Alarm, Site

    stmt = (
        select(Alarm, Site.code)
        .join(Site, Site.id == Alarm.site_id)
        .order_by(Alarm.created_at.desc(), Alarm.id.desc())
        .limit(min(limit, 500))
    )
    if status:
        stmt = stmt.where(Alarm.status == status)
    rows = (await session.execute(stmt)).all()
    return [
        {
            "id": str(alarm.id),
            "site_code": site_code,
            "severity": alarm.severity,
            "code": alarm.code,
            "title": alarm.title,
            "detail": alarm.detail,
            "status": alarm.status,
            "created_at": alarm.created_at,
        }
        for alarm, site_code in rows
    ]


@router.get("/center/overview")
async def center_overview(
    session: SessionDep, _user: CurrentUser
) -> dict[str, Any]:
    settings = get_settings()
    now = datetime.now(UTC)
    window = timedelta(seconds=settings.site_online_window_s)
    sites = (await session.execute(select(Site))).scalars().all()
    rows = []
    for s in sites:
        last_seen = s.last_seen_at
        if last_seen is not None and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        online = last_seen is not None and (now - last_seen) <= window
        rows.append(
            {
                "id": str(s.id),
                "code": s.code,
                "name": s.name,
                "status": s.status,
                "online": online,
                "last_seen_at": last_seen,
            }
        )
    return {
        "sites": rows,
        "online": sum(1 for r in rows if r["online"]),
        "total": len(rows),
    }
