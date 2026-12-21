"""站点 API（M1 骨架：列表，供前端建图选站点）。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.api.site_scope import local_site_id
from app.core.db import get_session
from app.core.rbac import require_permission
from app.core.security import CurrentUser

router = APIRouter(tags=["sites"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


@router.get("/sites")
async def list_sites(
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("map:read"))],
) -> list[dict[str, Any]]:
    from app.core.config import get_settings

    stmt = select(Site)
    if get_settings().mode != "center":
        stmt = stmt.where(Site.id == await local_site_id(session))
    sites = (await session.execute(stmt)).scalars().all()
    return [{"id": str(s.id), "code": s.code, "name": s.name} for s in sites]
