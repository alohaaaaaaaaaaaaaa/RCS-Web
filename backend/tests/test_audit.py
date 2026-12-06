"""审计服务测试：记录、按动作过滤、时间倒序。"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.application.audit.service import AuditService


async def setup(session: AsyncSession) -> tuple[Site, User]:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add_all([site, user])
    await session.commit()
    return site, user


async def test_record_and_list(session: AsyncSession) -> None:
    site, user = await setup(session)
    svc = AuditService(session)
    await svc.record(site.id, "publish.requested", "map_version", "v1", actor=user.id)
    await svc.record(site.id, "approval.approved", "map_version", "v1", actor=user.id,
                     reason="ok")
    await svc.record(site.id, "order.created", "order", "O1", actor=user.id)

    rows = await svc.list(site.id)
    assert len(rows) == 3
    # 时间倒序：最后写入的在最前
    assert rows[0].action == "order.created"

    only_publish = await svc.list(site.id, action="publish.requested")
    assert len(only_publish) == 1
    assert only_publish[0].target_id == "v1"


async def test_list_limit(session: AsyncSession) -> None:
    site, user = await setup(session)
    svc = AuditService(session)
    for i in range(5):
        await svc.record(site.id, "order.created", "order", f"O{i}", actor=user.id)
    rows = await svc.list(site.id, limit=2)
    assert len(rows) == 2
