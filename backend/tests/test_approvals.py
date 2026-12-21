"""审批流服务测试：请求、批准、驳回、自审批拦截、过期。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import ApprovalRequest, Site, User
from app.application.approvals.service import ApprovalError, ApprovalService


async def setup(session: AsyncSession) -> tuple[Site, User, User]:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    u1 = User(id=uuid.uuid4(), username=f"u1-{uuid.uuid4().hex[:6]}", password_hash="x")
    u2 = User(id=uuid.uuid4(), username=f"u2-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add_all([site, u1, u2])
    await session.commit()
    return site, u1, u2


async def test_request_and_approve(session: AsyncSession) -> None:
    site, u1, u2 = await setup(session)
    svc = ApprovalService(session)
    req = await svc.request(site.id, "map.publish", "map_version", uuid.uuid4(), u1.id)
    assert req.status == "pending"

    approved = await svc.approve(req.id, u2.id, "ok")
    assert approved.status == "approved"
    assert approved.decided_by == u2.id


async def test_self_approval_rejected(session: AsyncSession) -> None:
    site, u1, _ = await setup(session)
    svc = ApprovalService(session)
    req = await svc.request(site.id, "map.publish", "map_version", uuid.uuid4(), u1.id)
    with pytest.raises(ApprovalError, match="不能审批自己发起的请求"):
        await svc.approve(req.id, u1.id)


async def test_reject_and_double_decide(session: AsyncSession) -> None:
    site, u1, u2 = await setup(session)
    svc = ApprovalService(session)
    req = await svc.request(site.id, "map.publish", "map_version", uuid.uuid4(), u1.id)
    rejected = await svc.reject(req.id, u2.id, "no")
    assert rejected.status == "rejected"
    with pytest.raises(ApprovalError, match="不可操作"):
        await svc.approve(req.id, u2.id)


async def test_expired(session: AsyncSession) -> None:
    site, u1, u2 = await setup(session)
    svc = ApprovalService(session, expiry_minutes=30)
    req = await svc.request(site.id, "map.publish", "map_version", uuid.uuid4(), u1.id)
    # 手动改过期
    row = await session.get(ApprovalRequest, req.id)
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    with pytest.raises(ApprovalError, match="过期"):
        await svc.approve(req.id, u2.id)


async def test_list_pending(session: AsyncSession) -> None:
    site, u1, u2 = await setup(session)
    svc = ApprovalService(session)
    r1 = await svc.request(site.id, "map.publish", "map_version", uuid.uuid4(), u1.id)
    await svc.request(site.id, "map.publish", "map_version", uuid.uuid4(), u1.id)
    await svc.approve(r1.id, u2.id)
    pending = await svc.list_pending(site.id)
    assert len(pending) == 1


async def test_failed_job_and_decision_are_rolled_back_together(db):
    from fastapi import HTTPException
    from sqlalchemy import select

    from app.adapters.persistence.models import AuditLog, PublishJob
    from app.api.approval_routes import DecisionBody, approve
    from app.application.maps.service import MapService
    from tests.fakes import FakeKernel

    _, factory = db
    async with factory() as session:
        site, author, reviewer = await setup(session)
        maps = MapService(session)
        m = await maps.create_map(site.id, "draft", "Empty model")
        draft = await maps.get_or_create_draft(m.id)
        version = await maps.submit_draft(draft.id, author.id)
        req = await ApprovalService(session).request(
            site.id, "map.publish", "map_version", version.id, author.id
        )

    async with factory() as session:
        with pytest.raises(HTTPException) as invalid:
            await approve(req.id, DecisionBody(), session, reviewer, reviewer, FakeKernel())
        assert invalid.value.status_code == 422

    async with factory() as session:
        assert (await session.get(ApprovalRequest, req.id)).status == "pending"
        assert await session.scalar(select(AuditLog)) is None
        assert await session.scalar(select(PublishJob)) is None
