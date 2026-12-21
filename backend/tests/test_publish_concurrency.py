"""Regression tests for the PostgreSQL interleavings seen during real publishing."""

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text

from app.adapters.persistence.models import (
    ApprovalRequest,
    AuditLog,
    MapDraft,
    MapVersion,
    PublishJob,
    User,
)
from app.api.approval_routes import DecisionBody, approve, reject
from app.application.approvals.service import ApprovalService
from app.application.maps.service import ConflictError, MapService
from app.core.model_lock import ModelBusyError, order_submission_lock, plant_model_write_lock
from tests.fakes import FakeKernel
from tests.test_map_service import payload, setup


async def test_draft_competing_saves_and_stale_submit(pg_session_factory):
    factory = pg_session_factory
    async with factory() as session:
        m, svc = await setup(session)
        draft = await svc.get_or_create_draft(m.id)
        user = await session.scalar(select(User))
    async with factory() as a, factory() as b:
        # Keep both ORM objects alive to force both writers to see the old version.
        snapshots = await asyncio.gather(a.get(MapDraft, draft.id), b.get(MapDraft, draft.id))
        assert [row.lock_version for row in snapshots] == [0, 0]
        results = await asyncio.gather(
            MapService(a).save_draft(draft.id, {**payload(), "name": "A"}, expected_lock_version=0),
            MapService(b).save_draft(draft.id, {**payload(), "name": "B"}, expected_lock_version=0),
            return_exceptions=True,
        )
        assert sum(isinstance(r, ConflictError) for r in results) == 1
        assert sum(isinstance(r, MapDraft) for r in results) == 1
        loser = a if isinstance(results[0], ConflictError) else b
        with pytest.raises(ConflictError):
            await MapService(loser).submit_draft(draft.id, user.id, expected_lock_version=0)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(MapVersion)) == 0
        current = await session.get(MapDraft, draft.id)
        assert current.state == "EDITING" and current.lock_version == 1
        assert current.payload["name"] == ("B" if isinstance(results[0], ConflictError) else "A")


async def test_overlapping_approval_and_rejection(pg_session_factory):
    factory = pg_session_factory
    async with factory() as session:
        m, svc = await setup(session)
        requester = await session.scalar(select(User))
        a, b = User(username="approve"), User(username="reject")
        session.add_all([a, b])
        await session.commit()
        d = await svc.get_or_create_draft(m.id)
        await svc.save_draft(d.id, payload())
        v = await svc.submit_draft(d.id, requester.id)
        req = await ApprovalService(session).request(
            m.site_id, "map.publish", "map_version", v.id, requester.id
        )
    async with factory() as first, factory() as second:
        stale = await second.get(ApprovalRequest, req.id)
        assert stale.status == "pending"
        result = await approve(req.id, DecisionBody(), first, a, a, FakeKernel())
        assert result["state"] == "approved"
        with pytest.raises(HTTPException) as conflict:
            await reject(req.id, DecisionBody(), second, b, b, FakeKernel())
        assert conflict.value.status_code == 409
    async with factory() as session:
        assert (await session.get(ApprovalRequest, req.id)).status == "approved"
        assert (await session.scalars(select(PublishJob.approved_by))).all() == [a.id]
        assert (await session.scalars(select(AuditLog.action))).all() == ["approval.approved"]


async def test_model_exclusion_survives_commit_and_cancellation(pg_session_factory):
    factory = pg_session_factory
    ready = asyncio.Event()
    blocked = asyncio.Event()

    async def write_model():
        async with factory() as a, factory() as background, plant_model_write_lock(a):
            await a.execute(text("SELECT 1"))
            await background.execute(text("SELECT 1"))
            await background.commit()
            await a.commit()
            await a.execute(text("SELECT 1"))
            ready.set()
            await blocked.wait()

    async def next_model():
        async with factory() as session, plant_model_write_lock(session):
            blocked.set()

    async with asyncio.timeout(10):
        writer = asyncio.create_task(write_model())
        try:
            await ready.wait()
            async with factory() as order:
                with pytest.raises(ModelBusyError):
                    async with order_submission_lock(order):
                        pytest.fail("an order entered during model replacement")
            successor = asyncio.create_task(next_model())
            await asyncio.sleep(0.1)
            assert not blocked.is_set()
        finally:
            writer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await writer
        await successor
        assert blocked.is_set()
        async with (
            factory() as a,
            factory() as b,
            order_submission_lock(a),
            order_submission_lock(b),
        ):
            await b.commit()


async def test_publish_with_pending_recovery_rejects_fleet_and_orders(session):
    m, svc = await setup(session)
    user = await session.scalar(select(User))
    d = await svc.get_or_create_draft(m.id)
    await svc.save_draft(d.id, payload())
    version = await svc.submit_draft(d.id, user.id)
    session.add(
        PublishJob(
            site_id=m.site_id, map_version_id=version.id, requested_by=user.id, state="VERIFYING"
        )
    )
    await session.commit()
    for acquire in (plant_model_write_lock, order_submission_lock):
        with pytest.raises(ModelBusyError):
            async with acquire(session):
                pytest.fail("unfinished recovery must block writes")
    async with plant_model_write_lock(session, allow_recovery=True):
        pass
