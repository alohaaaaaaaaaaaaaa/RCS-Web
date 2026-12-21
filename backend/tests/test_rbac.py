"""RBAC 测试：种子、权限查询、幂等。"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Permission, Role, RolePermission, User, UserRole
from app.core.rbac import (
    PERMISSIONS,
    ROLE_INTEGRATION,
    ROLE_OPERATOR,
    ROLE_PERMISSIONS,
    ensure_integration_role,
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


async def test_integration_role_backfill_preserves_local_grants(session: AsyncSession) -> None:
    role_id = select(Role.id).where(Role.code == ROLE_INTEGRATION)
    await ensure_integration_role(session)
    assert await session.scalar(role_id) is None
    session.add_all(Permission(code=code, name=name) for code, name in PERMISSIONS)
    await session.commit()
    await ensure_integration_role(session)
    await session.commit()
    existing = await session.scalar(role_id)
    assert existing is not None
    granted = select(RolePermission).where(RolePermission.role_id == existing)
    permissions = (await session.scalars(granted)).all()
    assert {p.permission_code for p in permissions} == set(ROLE_PERMISSIONS[ROLE_INTEGRATION])
    assert await session.scalar(select(UserRole).where(UserRole.role_id == existing)) is None
    # 后续启动要保留站点已调整的权限。
    await session.delete(permissions[0])
    await session.commit()
    await ensure_integration_role(session)
    assert await session.scalar(role_id) == existing
    assert len((await session.scalars(granted)).all()) == len(permissions) - 1


async def test_postgres_concurrent_integration_role_backfill(pg_session_factory):
    async with pg_session_factory.begin() as session:
        session.add_all(Permission(code=code, name=name) for code, name in PERMISSIONS)

    async def start_worker():
        async with pg_session_factory.begin() as session:
            await ensure_integration_role(session)

    await asyncio.gather(*(start_worker() for _ in range(4)))
    async with pg_session_factory() as session:
        role = select(Role.id).where(Role.code == ROLE_INTEGRATION)
        role_id = (await session.scalars(role)).one()
        grants = await session.scalars(
            select(RolePermission.permission_code).where(RolePermission.role_id == role_id)
        )
        assert sorted(grants) == sorted(ROLE_PERMISSIONS[ROLE_INTEGRATION])
