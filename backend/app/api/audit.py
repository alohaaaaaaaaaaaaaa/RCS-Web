"""审计 API（M4）：只读查询。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import User
from app.application.audit.service import AuditService
from app.core.db import get_session
from app.core.rbac import require_permission
from app.core.site_context import SiteResolutionError, resolve_site

router = APIRouter(tags=["audit"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


@router.get("/audit")
async def list_audit(
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("audit:read"))],
    action: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    try:
        site = await resolve_site(session)
    except SiteResolutionError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    rows = await AuditService(session).list(site.id, action=action, limit=min(limit, 500))
    actor_ids = {r.actor for r in rows if r.actor is not None}
    actors = {
        u.id: u
        for u in (
            await session.execute(select(User).where(User.id.in_(actor_ids)))
        ).scalars()
    } if actor_ids else {}
    return [
        {
            "id": r.id,
            "action": r.action,
            "target_type": r.target_type,
            "target_id": r.target_id,
            "actor": str(r.actor) if r.actor else None,
            "actor_name": actors[r.actor].username if r.actor in actors else None,
            "reason": r.reason,
            "ok": r.ok,
            "ip": r.ip,
            "created_at": r.created_at,
        }
        for r in rows
    ]
