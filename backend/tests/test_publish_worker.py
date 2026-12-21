"""发布 worker 测试：租约抢占、执行、崩溃恢复（与内核核对）。"""

from __future__ import annotations

import asyncio
import copy
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, MapVersion, PublishJob, Site, User
from app.application.plant_model.precheck import compile_model
from app.application.publish.service import PublishService
from app.application.publish.worker import (
    claim_job,
    process_one,
    recover_stale_jobs,
)


def payload(name: str = "P1") -> dict:
    return {
        "name": name,
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}},
            {"name": "B", "position": {"x": 1000, "y": 0}},
        ],
        "paths": [
            {"name": "A-B", "srcPointName": "A", "destPointName": "B",
             "maxVelocity": 1000, "maxReverseVelocity": 0}
        ],
        "locationTypes": [{"name": "LT", "allowedOperations": ["NOP"]}],
        "locations": [
            {"name": "L1", "typeName": "LT", "position": {"x": 0, "y": 0},
             "links": [{"pointName": "A"}]}
        ],
        "blocks": [],
        "vehicles": [{"name": "V1", "envelopeKey": None}],
        "properties": [],
    }


class FakeKernel:
    def __init__(self) -> None:
        self.model: dict | None = None
        self.orders: list[dict] = []
        self.vehicles: list[dict] = [
            {"name": "V1", "currentPosition": "A", "state": "IDLE", "paused": False,
             "integrationLevel": "TO_BE_UTILIZED"}
        ]
        self.puts: list[dict] = []

    async def list_transport_orders(self):
        return list(self.orders)

    async def list_vehicles(self):
        return list(self.vehicles)

    async def put_plant_model(self, model):
        self.model = copy.deepcopy(model)
        self.puts.append(copy.deepcopy(model))

    async def get_plant_model(self):
        return copy.deepcopy(self.model) if self.model else {}

    async def topology_update(self, _):
        return None

    async def pause_vehicle(self, name):
        next(v for v in self.vehicles if v["name"] == name)["paused"] = True

    async def resume_vehicle(self, name):
        next(v for v in self.vehicles if v["name"] == name)["paused"] = False

    async def aclose(self):
        return None


async def seed(
    session: AsyncSession, name: str = "P1"
) -> tuple[Site, MapVersion, PublishJob]:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add_all([site, user])
    await session.commit()
    m = Map(site_id=site.id, code=f"M-{uuid.uuid4().hex[:4]}", name="M")
    session.add(m)
    await session.commit()
    v = MapVersion(map_id=m.id, revision=1, payload=payload(name), sha256="x")
    session.add(v)
    await session.commit()
    job = PublishJob(
        site_id=site.id,
        map_version_id=v.id,
        state="QUEUED",
        strategy="static_window",
        requested_by=user.id,
    )
    session.add(job)
    await session.commit()
    return site, v, job


async def test_claim_only_once(session: AsyncSession) -> None:
    await seed(session)
    first = await claim_job(session, "w1")
    assert first is not None
    assert first.lease_owner == "w1"
    second = await claim_job(session, "w2")
    assert second is None  # 租约未过期，第二个 worker 抢不到


async def test_process_one_runs_job(session_factory) -> None:
    async with session_factory() as s:
        _, version, job = await seed(s)
        job_id = job.id
    kernel = FakeKernel()

    did = await process_one(session_factory, lambda: kernel, "w1")
    assert did is True

    async with session_factory() as s:
        row = await s.get(PublishJob, job_id)
        assert row.state == "ACTIVE"
        assert row.lease_owner is None
        assert kernel.puts and kernel.puts[0]["points"][0]["name"] == "A"


async def test_process_one_no_job(session_factory) -> None:
    kernel = FakeKernel()
    assert await process_one(session_factory, lambda: kernel, "w1") is False


async def test_recover_active_when_kernel_matches(session: AsyncSession) -> None:
    _, version, job = await seed(session)
    kernel = FakeKernel()
    kernel.model = compile_model(version.payload)  # 内核已是新模型（编译后形状）
    job.state = "PUBLISHING"
    job.lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()

    n = await recover_stale_jobs(session, kernel, "w1")
    assert n == 1
    row = await session.get(PublishJob, job.id)
    assert row.state == "ACTIVE"


async def test_recover_rolls_back_when_kernel_differs(session: AsyncSession) -> None:
    _, version, job = await seed(session, name="P2")
    # 上一 ACTIVE 版本（旧模型）
    old_version = MapVersion(map_id=version.map_id, revision=0, payload=payload("OLD"), sha256="y")
    session.add(old_version)
    await session.commit()
    prev_job = PublishJob(
        site_id=job.site_id, map_version_id=old_version.id, state="ACTIVE",
        strategy="static_window", requested_by=job.requested_by,
    )
    session.add(prev_job)
    await session.commit()

    kernel = FakeKernel()
    kernel.model = copy.deepcopy(old_version.payload)  # 内核仍是旧模型
    job.state = "VERIFYING"
    job.lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()

    n = await recover_stale_jobs(session, kernel, "w1")
    assert n == 1
    row = await session.get(PublishJob, job.id)
    assert row.state == "ROLLED_BACK"
    assert kernel.model["name"] == "OLD"


async def test_recover_first_publish_without_previous_uses_pre_snapshot(
    session: AsyncSession,
) -> None:
    _, version, job = await seed(session, name="P-NEW")
    old = payload("OLD-SEED")
    job.state = "VERIFYING"
    job.pre_publish_model = old
    job.lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()

    kernel = FakeKernel()
    kernel.model = copy.deepcopy(old)  # 崩溃后核对：内核不是新模型

    n = await recover_stale_jobs(session, kernel, "w1")

    assert n == 1
    row = await session.get(PublishJob, job.id)
    assert row.state == "ROLLED_BACK"
    assert kernel.model["name"] == "OLD-SEED"


async def test_worker_recovers_lease_that_expires_after_startup(session_factory, monkeypatch):
    from app.application.publish import worker

    async with session_factory() as session:
        _, version, job = await seed(session)
        job.state = "VERIFYING"
        job.lease_owner = "crashed"
        job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=10)
        await session.commit()
        job_id = job.id
    kernel = FakeKernel()
    kernel.model = compile_model(version.payload)
    stop, wake = asyncio.Event(), asyncio.Event()
    polls = 0

    async def on_poll(*args):
        nonlocal polls
        polls += 1
        async with session_factory() as session:
            current = await session.get(PublishJob, job_id)
            if polls == 1:
                assert current.state == "VERIFYING"
                current.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
                wake.set()
            else:
                stop.set()
                wake.set()
        return False

    monkeypatch.setattr(worker, "process_one", on_poll)
    await asyncio.wait_for(
        worker.run_publish_worker(session_factory, lambda: kernel, stop, wake, poll_s=0.01),
        timeout=2,
    )
    async with session_factory() as session:
        row = await session.get(PublishJob, job_id)
        assert row.state == "ACTIVE" and row.lease_owner is None
    assert polls == 2 and kernel.puts == []


async def test_interrupted_quiesce_only_restores_pauses_and_blocks_queue(session):
    _, version, job = await seed(session)
    kernel = FakeKernel()
    kernel.vehicles[0]["paused"] = True
    kernel.orders = [{"name": "Busy", "state": "BEING_PROCESSED"}]
    job.pre_publish_model = {
        "model": payload("Old"),
        "vehicle_states": {"V1": {"paused": False, "level": None}},
    }
    job.state = "QUIESCING"
    queued = PublishJob(
        site_id=job.site_id, map_version_id=version.id, requested_by=job.requested_by
    )
    session.add(queued)
    await session.commit()
    assert await claim_job(session, "w2") is None
    assert await recover_stale_jobs(session, kernel, "w2") == 1
    assert job.state == "FAILED" and kernel.puts == []
    assert not kernel.vehicles[0]["paused"]
    assert (await claim_job(session, "w2")).id == queued.id


async def test_crash_during_put_recovers_persisted_vehicle_state(session_factory):
    kernel = FakeKernel()
    kernel.model = payload("Old")
    kernel.vehicles[0]["paused"] = True
    original_put = kernel.put_plant_model

    async with session_factory() as session:
        _, _, job = await seed(session)
        job_id = job.id

        async def crash_after_apply(model):
            async with session_factory() as check:
                persisted = await check.get(PublishJob, job_id)
                assert persisted.state == "PUBLISHING"
                assert persisted.pre_publish_model["vehicle_states"]["V1"]["paused"] is True
            await original_put(model)
            kernel.vehicles[0]["paused"] = False
            raise asyncio.CancelledError

        kernel.put_plant_model = crash_after_apply
        with pytest.raises(asyncio.CancelledError):
            await PublishService(session, kernel).execute(job_id)

    async with session_factory() as session:
        assert await recover_stale_jobs(session, kernel, "w2") == 1
        assert (await session.get(PublishJob, job_id)).state == "ACTIVE"
    assert kernel.vehicles[0]["paused"] and len(kernel.puts) == 1


async def test_recover_rollback_never_promotes_new_model_or_writes_while_busy(session):
    _, version, job = await seed(session)
    kernel = FakeKernel()
    kernel.model = compile_model(version.payload)
    kernel.orders = [{"name": "Busy", "state": "BEING_PROCESSED"}]
    job.state = "ROLLING_BACK"
    job.pre_publish_model = payload("Old")
    job_id = job.id
    await session.commit()
    assert await recover_stale_jobs(session, kernel, "w2") == 0
    assert (await session.get(PublishJob, job_id)).state == "ROLLING_BACK"
    assert kernel.puts == []
    kernel.orders.clear()
    assert await recover_stale_jobs(session, kernel, "w2") == 1
    assert (await session.get(PublishJob, job_id)).state == "ROLLED_BACK"
    assert kernel.model["name"] == "Old" and len(kernel.puts) == 1


async def test_blocked_claim_does_not_consume_attempt(session_factory, monkeypatch):
    from app.core.model_lock import ModelBusyError

    async with session_factory() as session:
        _, _, job = await seed(session)
        job_id = job.id

    async def busy(*args, **kwargs):
        raise ModelBusyError()

    monkeypatch.setattr(PublishService, "execute", busy)
    assert not await process_one(session_factory, FakeKernel, "w2")
    async with session_factory() as session:
        row = await session.get(PublishJob, job_id)
        assert row.state == "QUEUED" and row.attempts == 0
        assert row.lease_owner is None and row.lease_expires_at is None


async def test_claim_and_recovery_do_not_cross_sites(session, monkeypatch):
    from app.core.config import get_settings

    _, _, foreign = await seed(session, "Foreign")
    local, _, own = await seed(session, "Local")
    monkeypatch.setattr(get_settings(), "site_id", local.code)
    foreign.state = "VERIFYING"
    await session.commit()
    kernel = FakeKernel()
    assert await recover_stale_jobs(session, kernel, "w") == 0
    assert not kernel.puts and foreign.state == "VERIFYING"
    assert (await claim_job(session, "w")).id == own.id
    foreign.state = "QUEUED"
    await session.commit()
    assert await claim_job(session, "w2") is None
    assert foreign.lease_owner is None and foreign.attempts == 0
    from app.application.publish.service import PublishError

    with pytest.raises(PublishError, match="当前站点"):
        await PublishService(session, kernel).execute(foreign.id)
    assert not kernel.puts


@pytest.mark.parametrize("snapshot_missing", [False, True])
async def test_legacy_quiescing_after_kernel_write_is_verified(session, snapshot_missing):
    _, version, job = await seed(session, "New")
    job.state = "QUIESCING"
    job.pre_publish_model = None if snapshot_missing else payload("Old")
    await session.commit()
    kernel = FakeKernel()
    kernel.model = compile_model(version.payload)
    if not snapshot_missing:
        kernel.model["vehicles"] = payload("Old")["vehicles"]
    assert await recover_stale_jobs(session, kernel, "w") == 1
    assert job.state == "ACTIVE" and not kernel.puts


async def test_uncertain_legacy_quiescing_keeps_gate_closed(session):
    _, _, job = await seed(session, "New")
    job.state = "QUIESCING"
    job.pre_publish_model = payload("Old")
    await session.commit()
    job_id = job.id
    kernel = FakeKernel()
    kernel.model = payload("Unexpected")
    assert await recover_stale_jobs(session, kernel, "w") == 0
    assert (await session.get(PublishJob, job_id)).state == "QUIESCING"
    assert not kernel.puts
