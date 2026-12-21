"""发布 worker 测试：租约抢占、执行、崩溃恢复（与内核核对）。"""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, MapVersion, PublishJob, Site, User
from app.application.plant_model.precheck import compile_model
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
        self.vehicles: list[dict] = [{"name": "V1", "currentPosition": "A"}]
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
        return None

    async def resume_vehicle(self, name):
        return None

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
