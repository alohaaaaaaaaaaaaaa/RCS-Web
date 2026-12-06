"""RBAC 测试：种子、权限查询、幂等。"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Role, User, UserRole
from app.core.rbac import (
    PERMISSIONS,
    ROLE_OPERATOR,
    ROLE_PERMISSIONS,
    seed_rbac,
    user_permissions,
)


async def test_seed_and_permissions(session: AsyncSession) -> None:
    admin = User(id=uuid.uuid4(), username="admin-t", password_hash="x")
    session.add(admin)
    await session.commit()

    await seed_rbac(session, admin)
    perms = await user_permissions(session, admin)
    assert perms == {code for code, _ in PERMISSIONS}
    assert "map:publish" in perms
    assert "order:create" in perms

    # 幂等：再跑一次不报错、不重复
    await seed_rbac(session, admin)
    perms2 = await user_permissions(session, admin)
    assert perms2 == perms


async def test_operator_subset(session: AsyncSession) -> None:
    admin = User(id=uuid.uuid4(), username="admin-t2", password_hash="x")
    op = User(id=uuid.uuid4(), username="op-t", password_hash="x")
    session.add_all([admin, op])
    await session.commit()
    await seed_rbac(session, admin)

    role = (
        await session.execute(select(Role).where(Role.code == ROLE_OPERATOR))
    ).scalars().first()
    assert role is not None
    session.add(UserRole(user_id=op.id, role_id=role.id))
    await session.commit()

    perms = await user_permissions(session, op)
    assert perms == set(ROLE_PERMISSIONS[ROLE_OPERATOR])
    assert "map:publish" not in perms
