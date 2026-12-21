"""站点 API（M1 骨架：列表，供前端建图选站点）。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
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
    sites = (await session.execute(select(Site))).scalars().all()
    return [{"id": str(s.id), "code": s.code, "name": s.name} for s in sites]
