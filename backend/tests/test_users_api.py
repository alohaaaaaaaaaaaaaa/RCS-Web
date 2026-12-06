"""用户/角色管理测试：创建、角色绑定、唯一性。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Role, User, UserRole
from app.core.rbac import seed_rbac


async def seed(session: AsyncSession) -> None:
    admin = User(id=uuid.uuid4(), username=f"root-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add(admin)
    await session.commit()
    await seed_rbac(session, admin)


async def test_seed_creates_roles(session: AsyncSession) -> None:
    await seed(session)
    roles = (await session.execute(select(Role))).scalars().all()
    codes = {r.code for r in roles}
    assert {"admin", "operator", "viewer"} <= codes


async def test_bind_roles_flow(session: AsyncSession) -> None:
    await seed(session)
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add(user)
    await session.commit()

    # 模拟 API 的绑定逻辑（复用同一会话）
    from app.api.users import _bind_roles

    await _bind_roles(session, user.id, ["viewer"])
    await session.commit()

    bound = (
        await session.execute(
            select(Role.code)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user.id)
        )
    ).scalars().all()
    assert bound == ["viewer"]


async def test_bind_unknown_role(session: AsyncSession) -> None:
    await seed(session)
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add(user)
    await session.commit()

    from fastapi import HTTPException

    from app.api.users import _bind_roles

    with pytest.raises(HTTPException, match="角色不存在"):
        await _bind_roles(session, user.id, ["ghost"])
