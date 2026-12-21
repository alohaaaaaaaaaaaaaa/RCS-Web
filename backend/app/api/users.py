"""用户/角色管理 API（M4）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import RefreshToken, Role, User, UserRole
from app.core.db import get_session
from app.core.rbac import require_permission
from app.core.security import hash_password_async
from app.core.site_context import resolve_site_or_none

router = APIRouter(tags=["users"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class CreateUserBody(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = ""
    roles: list[str] = []


class SetRolesBody(BaseModel):
    roles: list[str]


class ResetPasswordBody(BaseModel):
    new_password: str = Field(min_length=8, max_length=128)


class SetStatusBody(BaseModel):
    status: str
@router.get("/users")
async def list_users(
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("user:manage"))],
) -> list[dict[str, Any]]:
    users = (await session.execute(select(User))).scalars().all()
    role_map: dict[uuid.UUID, list[str]] = {}
    for ur, role in (
        await session.execute(
            select(UserRole, Role).join(Role, Role.id == UserRole.role_id)
        )
    ).all():
        role_map.setdefault(ur.user_id, []).append(role.code)
    return [
        {
            "id": str(u.id),
            "username": u.username,
            "display_name": u.display_name,
            "status": u.status,
            "roles": role_map.get(u.id, []),
            "last_login_at": u.last_login_at,
        }
        for u in users
    ]


@router.get("/roles")
async def list_roles(
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("role:manage"))],
) -> list[dict[str, Any]]:
    roles = (await session.execute(select(Role))).scalars().all()
    return [
        {"id": str(r.id), "code": r.code, "name": r.name, "description": r.description}
        for r in roles
    ]


@router.post("/users")
async def create_user(
    body: CreateUserBody,
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("user:manage"))],
) -> dict[str, Any]:
    existing = (
        await session.execute(select(User).where(User.username == body.username))
    ).scalars().first()
    if existing is not None:
        raise HTTPException(status_code=409, detail="用户名已存在")
    user = User(
        id=uuid.uuid4(),
        username=body.username,
        display_name=body.display_name or body.username,
        password_hash=await hash_password_async(body.password),
    )
    session.add(user)
    await session.flush()
    await _bind_roles(session, user.id, body.roles)

    from app.application.audit.service import AuditService

    site = await resolve_site_or_none(session)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "user.created",
            "user",
            str(user.id),
            actor=_perm.id,
            after={"username": user.username, "roles": body.roles},
        )
    await session.commit()
    return {"id": str(user.id), "username": user.username, "roles": body.roles}


@router.put("/users/{user_id}/roles")
async def set_roles(
    user_id: uuid.UUID,
    body: SetRolesBody,
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("role:manage"))],
) -> dict[str, Any]:
    await _lock_admin_role(session)
    user = await session.get(User, user_id, populate_existing=True)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if (
        user.status == "active"
        and "admin" not in body.roles
        and await _has_role(session, user_id, "admin")
    ):
        await _ensure_not_last_admin(session, user_id)
    await session.execute(
        delete(UserRole).where(UserRole.user_id == user_id)
    )
    await _bind_roles(session, user_id, body.roles)

    from app.application.audit.service import AuditService

    site = await resolve_site_or_none(session)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "user.roles_updated",
            "user",
            str(user_id),
            actor=_perm.id,
            after={"username": user.username, "roles": body.roles},
        )
    await session.commit()
    return {"id": str(user_id), "roles": body.roles}


@router.put("/users/{user_id}/password")
async def reset_password(
    user_id: uuid.UUID,
    body: ResetPasswordBody,
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("user:manage"))],
) -> dict[str, Any]:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    user.password_hash = await hash_password_async(body.new_password)
    await session.flush()
    # 改密后旧会话立即失效（否则被改密的账号还能用旧 refresh 续期最长 7 天）
    await _revoke_user_sessions(session, user_id)

    from app.application.audit.service import AuditService

    site = await resolve_site_or_none(session)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "user.password_reset",
            "user",
            str(user_id),
            actor=_perm.id,
            after={"username": user.username},
        )
    await session.commit()
    return {"ok": True}


@router.put("/users/{user_id}/status")
async def set_status(
    user_id: uuid.UUID,
    body: SetStatusBody,
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("user:manage"))],
) -> dict[str, Any]:
    if body.status not in ("active", "disabled"):
        raise HTTPException(status_code=422, detail="账号状态只能是 active 或 disabled")
    await _lock_admin_role(session)
    user = await session.get(User, user_id, populate_existing=True)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if body.status == "disabled":
        if user.id == _perm.id:
            raise HTTPException(status_code=409, detail="不能停用当前登录账号")
        if user.status == "active" and await _has_role(session, user_id, "admin"):
            await _ensure_not_last_admin(session, user_id)
    previous = user.status
    user.status = body.status
    if body.status == "disabled":
        await session.flush()
        await _revoke_user_sessions(session, user_id)

    from app.application.audit.service import AuditService

    site = await resolve_site_or_none(session)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "user.status_updated",
            "user",
            str(user_id),
            actor=_perm.id,
            before={"status": previous},
            after={"username": user.username, "status": body.status},
        )
    await session.commit()
    return {"id": str(user_id), "status": body.status}


async def _revoke_user_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    """吊销该用户全部未吊销的 refresh token（改密/停用时调用）。"""
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )


async def _has_role(session: AsyncSession, user_id: uuid.UUID, code: str) -> bool:
    row = (
        await session.execute(
            select(UserRole)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.user_id == user_id, Role.code == code)
        )
    ).scalars().first()
    return row is not None


async def _lock_admin_role(session: AsyncSession) -> None:
    # Serialise demotion and disable checks even if targeting different admins.
    await session.scalar(select(Role.id).where(Role.code == "admin").with_for_update())


async def _ensure_not_last_admin(session: AsyncSession, user_id: uuid.UUID) -> None:
    count = await session.scalar(
        select(func.count(func.distinct(User.id)))
        .select_from(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.code == "admin", User.status == "active", User.id != user_id)
    )
    if not count:
        raise HTTPException(status_code=409, detail="系统必须保留至少一个启用中的管理员")


async def _bind_roles(session: AsyncSession, user_id: uuid.UUID, codes: list[str]) -> None:
    if not codes:
        return
    roles = (
        await session.execute(select(Role).where(Role.code.in_(codes)))
    ).scalars().all()
    found = {r.code for r in roles}
    missing = [c for c in codes if c not in found]
    if missing:
        raise HTTPException(status_code=422, detail=f"角色不存在: {missing}")
    for role in roles:
        session.add(UserRole(user_id=user_id, role_id=role.id))
