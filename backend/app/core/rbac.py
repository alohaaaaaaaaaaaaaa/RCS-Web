"""RBAC：权限点、角色种子、权限校验依赖（M4）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import (
    Permission,
    Role,
    RolePermission,
    User,
    UserRole,
)
from app.core.db import get_session
from app.core.security import CurrentUser

# 权限点清单（蓝图 §6.5）
PERMISSIONS: list[tuple[str, str]] = [
    ("map:read", "查看地图"),
    ("map:edit", "编辑地图/草稿"),
    ("map:publish", "发布地图版本"),
    ("order:read", "查看订单"),
    ("order:create", "创建订单"),
    ("order:cancel", "撤销订单"),
    ("vehicle:read", "查看车辆"),
    ("vehicle:control", "控制车辆（暂停/上线）"),
    ("alarm:read", "查看告警"),
    ("alarm:ack", "确认告警"),
    ("kernel:read", "查看内核状态"),
    ("kernel:config", "修改内核配置"),
    ("audit:read", "查看审计"),
    ("site:manage", "管理站点"),
    ("user:manage", "管理用户"),
    ("role:manage", "管理角色"),
]

ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"
ROLE_VIEWER = "viewer"

ROLE_PERMISSIONS: dict[str, list[str]] = {
    ROLE_ADMIN: [code for code, _ in PERMISSIONS],
    ROLE_OPERATOR: [
        "map:read",
        "order:read",
        "order:create",
        "order:cancel",
        "vehicle:read",
        "vehicle:control",
        "alarm:read",
        "alarm:ack",
        "kernel:read",
    ],
    ROLE_VIEWER: ["map:read", "order:read", "vehicle:read", "alarm:read", "kernel:read"],
}


async def seed_rbac(session: AsyncSession, admin_user: User) -> None:
    """初始化权限点、三个内置角色，并给管理员绑定 admin 角色（幂等）。"""
    existing = {
        p.code for p in (await session.execute(select(Permission))).scalars().all()
    }
    for code, name in PERMISSIONS:
        if code not in existing:
            session.add(Permission(code=code, name=name))

    roles: dict[str, Role] = {}
    for code in (ROLE_ADMIN, ROLE_OPERATOR, ROLE_VIEWER):
        role = (
            await session.execute(select(Role).where(Role.code == code))
        ).scalars().first()
        if role is None:
            role = Role(code=code, name=code, description=f"内置角色 {code}")
            session.add(role)
            await session.flush()
        roles[code] = role

    existing_rp = {
        (rp.role_id, rp.permission_code)
        for rp in (await session.execute(select(RolePermission))).scalars().all()
    }
    for role_code, perms in ROLE_PERMISSIONS.items():
        role = roles[role_code]
        for perm in perms:
            if (role.id, perm) not in existing_rp:
                session.add(RolePermission(role_id=role.id, permission_code=perm))

    admin_role = roles[ROLE_ADMIN]
    existing_ur = (
        await session.execute(
            select(UserRole).where(
                UserRole.user_id == admin_user.id, UserRole.role_id == admin_role.id
            )
        )
    ).scalars().first()
    if existing_ur is None:
        session.add(UserRole(user_id=admin_user.id, role_id=admin_role.id))
    await session.commit()


async def user_permissions(session: AsyncSession, user: User) -> set[str]:
    rows = (
        await session.execute(
            select(RolePermission.permission_code)
            .join(UserRole, UserRole.role_id == RolePermission.role_id)
            .where(UserRole.user_id == user.id)
        )
    ).scalars().all()
    return set(rows)


def require_permission(code: str) -> Callable[[User, AsyncSession], Awaitable[User]]:
    """FastAPI 依赖工厂：校验当前用户拥有指定权限点。"""

    async def _dep(
        user: CurrentUser,
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> User:
        if code not in await user_permissions(session, user):
            raise HTTPException(status_code=403, detail=f"缺少权限: {code}")
        return user

    return _dep
