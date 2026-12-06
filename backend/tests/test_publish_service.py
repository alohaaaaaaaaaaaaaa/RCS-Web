"""发布事务状态机测试（FakeKernel + SQLite）。"""

from __future__ import annotations

import copy
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, MapVersion, Site, User
from app.application.publish.service import PublishError, PublishService


def payload() -> dict:
    return {
        "name": "TestPlant",
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}},
            {"name": "B", "position": {"x": 1000, "y": 0}},
        ],
        "paths": [
            {
                "name": "A-B",
                "srcPointName": "A",
                "destPointName": "B",
                "maxVelocity": 1000,
                "maxReverseVelocity": 0,
            }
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
            {"name": "V1", "currentPosition": "A", "integrationLevel": "TO_BE_UTILIZED"}
        ]
        self.paused: list[str] = []
        self.resumed: list[str] = []
        self.integration_levels: list[tuple[str, str]] = []
        self.puts: list[dict] = []
        self.fail_puts = 0  # 计数器：>0 时接下来的 N 次 PUT 抛异常（模拟只坏第一次）

    async def list_transport_orders(self):
        return list(self.orders)

    async def put_plant_model(self, model):
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise RuntimeError("simulated put failure")
        self.model = copy.deepcopy(model)
        self.puts.append(copy.deepcopy(model))
        # 模拟 openTCS：PUT model 后车辆集成等级被重置
        for v in self.vehicles:
            v["integrationLevel"] = "TO_BE_RESPECTED"

    async def get_plant_model(self):
        return copy.deepcopy(self.model) if self.model is not None else {}

    async def topology_update(self, paths=None):
        return None

    async def list_vehicles(self):
        return list(self.vehicles)

    async def pause_vehicle(self, name):
        self.paused.append(name)

    async def resume_vehicle(self, name):
        self.resumed.append(name)

    async def set_integration_level(self, name, level):
        self.integration_levels.append((name, level))
        for v in self.vehicles:
            if v["name"] == name:
                v["integrationLevel"] = level


async def setup_map(session: AsyncSession) -> Map:
    user = User(id=uuid.uuid4(), username="tester")
    site = Site(id=uuid.uuid4(), code="S1", name="Site 1")
    session.add_all([user, site])
    await session.commit()
    m = Map(id=uuid.uuid4(), site_id=site.id, code="M1", name="Map 1")
    session.add(m)
    await session.commit()
    return m


async def add_version(session: AsyncSession, m: Map, rev: int, p: dict) -> MapVersion:
    import hashlib
    import json

    v = MapVersion(
        id=uuid.uuid4(),
        map_id=m.id,
        revision=rev,
        payload=p,
        sha256=hashlib.sha256(
            json.dumps(p, sort_keys=True).encode()
        ).hexdigest(),
        precheck={},
    )
    session.add(v)
    await session.commit()
    return v


async def make_job(session, fake, version, **kw):
    svc = PublishService(session, fake, quiesce_timeout_s=kw.pop("timeout", 1.0))
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:8]}")
    session.add(user)
    await session.commit()
    job = await svc.create_job(version.id, requested_by=user.id, **kw)
    return svc, job


async def test_happy_path(session, ):
    fake = FakeKernel()
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "ACTIVE"
    assert fake.model is not None
    assert {p["name"] for p in fake.model["points"]} == {"A", "B"}
    assert fake.paused == ["V1"]
    assert fake.resumed == ["V1"]


async def test_publish_restores_vehicle_integration_level(session):
    """PUT model 会重置集成等级；发布成功后应自动恢复操作员设置。"""
    fake = FakeKernel()
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)

    await svc.execute(job.id)

    assert fake.integration_levels == [("V1", "TO_BE_UTILIZED")]
    assert fake.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


async def test_precheck_blocks(session):
    fake = FakeKernel()
    m = await setup_map(session)
    bad = payload()
    bad["paths"].append(
        {"name": "A-X", "srcPointName": "A", "destPointName": "X",
         "maxVelocity": 1000, "maxReverseVelocity": 0}
    )
    v = await add_version(session, m, 1, bad)
    svc = PublishService(session, fake, quiesce_timeout_s=1.0)
    user = User(id=uuid.uuid4(), username="u2")
    session.add(user)
    await session.commit()
    with pytest.raises(PublishError, match="静态预检"):
        await svc.create_job(v.id, requested_by=user.id)


async def test_quiesce_timeout(session):
    fake = FakeKernel()
    fake.orders = [{"name": "O1", "state": "BEING_PROCESSED"}]
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v, timeout=0.5)
    with pytest.raises(PublishError, match="静默窗口"):
        await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "FAILED"
    assert "静默窗口" in (job.error or "")


async def test_vehicle_position_missing_does_not_block_map_publish(session):
    fake = FakeKernel()
    fake.vehicles = [{"name": "V1", "currentPosition": "GhostPoint"}]
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    # 地图和车辆解耦：地图可以发布，车辆就位是发布后的独立事项。
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "ACTIVE"


async def test_verify_failure_rolls_back(session):
    fake = FakeKernel()
    m = await setup_map(session)
    v1 = await add_version(session, m, 1, payload())
    svc, job1 = await make_job(session, fake, v1)
    await svc.execute(job1.id)

    # v2 合法（多一个点 C），验证失败由 fake 的"篡改 GET"触发
    p2 = payload()
    p2["points"] = [*p2["points"], {"name": "C", "position": {"x": 2000, "y": 0}}]
    p2["paths"] = [
        *p2["paths"],
        {"name": "B-C", "srcPointName": "B", "destPointName": "C",
         "maxVelocity": 1000, "maxReverseVelocity": 0},
    ]
    v2 = await add_version(session, m, 2, p2)
    svc2, job2 = await make_job(session, fake, v2)

    async def tampered_get():
        got = copy.deepcopy(fake.model)
        got["points"] = got["points"][:1]
        return got

    fake.get_plant_model = tampered_get  # type: ignore[assignment]

    with pytest.raises(PublishError, match="校验失败"):
        await svc2.execute(job2.id)
    await session.refresh(job2)
    assert job2.state == "ROLLED_BACK"
    # 内核模型应回滚到 v1 的完整两点
    assert {p["name"] for p in fake.model["points"]} == {"A", "B"}


async def test_put_failure_rolls_back(session):
    fake = FakeKernel()
    m = await setup_map(session)
    v1 = await add_version(session, m, 1, payload())
    svc, job1 = await make_job(session, fake, v1)
    await svc.execute(job1.id)

    v2 = await add_version(session, m, 2, payload())
    svc2, job2 = await make_job(session, fake, v2)
    fake.fail_puts = 1  # 只让发布 PUT 失败一次，回滚 PUT 允许成功
    with pytest.raises(PublishError, match="simulated put failure"):
        await svc2.execute(job2.id)
    await session.refresh(job2)
    assert job2.state == "ROLLED_BACK"
    assert fake.model is not None
    # 回滚 PUT 也会重置集成等级；失败路径同样要恢复
    assert fake.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


async def test_supersede(session):
    fake = FakeKernel()
    m = await setup_map(session)
    v1 = await add_version(session, m, 1, payload())
    svc, job1 = await make_job(session, fake, v1)
    await svc.execute(job1.id)
    v2 = await add_version(session, m, 2, payload())
    svc2, job2 = await make_job(session, fake, v2)
    await svc2.execute(job2.id)
    await session.refresh(job1)
    await session.refresh(job2)
    assert job2.state == "ACTIVE"
    assert job1.state == "SUPERSEDED"

async def test_publish_rejects_empty_map(session):
    fake = FakeKernel()
    m = await setup_map(session)
    empty = {
        "name": "Empty",
        "points": [],
        "paths": [],
        "locationTypes": [],
        "locations": [],
        "blocks": [],
        "vehicles": [],
        "properties": [],
    }
    v = await add_version(session, m, 1, empty)
    svc = PublishService(session, fake, quiesce_timeout_s=1.0)
    user = User(id=uuid.uuid4(), username="empty-user")
    session.add(user)
    await session.commit()
    with pytest.raises(PublishError, match="没有任何点位"):
        await svc.create_job(v.id, requested_by=user.id)

async def test_publish_rejects_incomplete_map(session):
    fake = FakeKernel()
    m = await setup_map(session)
    incomplete = {
        "name": "Incomplete",
        "points": [{"name": "A", "position": {"x": 0, "y": 0}}],
        "paths": [],
        "locationTypes": [],
        "locations": [],
        "blocks": [],
        "vehicles": [],
        "properties": [],
    }
    v = await add_version(session, m, 1, incomplete)
    svc = PublishService(session, fake, quiesce_timeout_s=1.0)
    user = User(id=uuid.uuid4(), username="incomplete-user")
    session.add(user)
    await session.commit()
    with pytest.raises(PublishError, match="没有任何路径"):
        await svc.create_job(v.id, requested_by=user.id)


async def test_publish_keeps_kernel_vehicles_ignoring_map(session) -> None:
    """车辆不归地图管：地图里没有车 / 车不一样，发布后内核里的车辆定义保持不变。"""
    fake = FakeKernel()
    vda_vehicle = {
        "name": "V1",
        "maxVelocity": 1500,
        "maxReverseVelocity": 0,
        "properties": [{"name": "vda5050:serialNumber", "value": "SN-1"}],
    }
    fake.model = {**payload(), "vehicles": [vda_vehicle]}
    m = await setup_map(session)
    p = payload()
    p["vehicles"] = []  # 新建的空白地图没有车
    v = await add_version(session, m, 1, p)
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "ACTIVE", job.error
    assert [x["name"] for x in fake.model["vehicles"]] == ["V1"]
    assert fake.model["vehicles"][0]["properties"] == vda_vehicle["properties"]
    assert fake.model["vehicles"][0]["maxVelocity"] == 1500


async def test_first_publish_uses_map_vehicles_when_kernel_has_none(session) -> None:
    fake = FakeKernel()  # 内核还没有模型
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "ACTIVE"
    assert [x["name"] for x in fake.model["vehicles"]] == ["V1"]


async def test_first_publish_verify_failure_restores_pre_publish_model(session):
    """首次发布没有上一 ACTIVE；PUT 后校验失败也应恢复发布前内核模型。"""
    fake = FakeKernel()
    seed = payload()
    seed["name"] = "Seed"
    fake.model = copy.deepcopy(seed)
    m = await setup_map(session)
    new = payload()
    new["name"] = "New"
    v = await add_version(session, m, 1, new)
    svc, job = await make_job(session, fake, v)

    original_get = fake.get_plant_model
    calls = 0

    async def tampered_get():
        nonlocal calls
        calls += 1
        got = await original_get()
        # call 1: _current_vehicles; call 2: pre-publish snapshot; call 3: verify
        if calls >= 3:
            got["points"] = got["points"][:1]
        return got

    fake.get_plant_model = tampered_get  # type: ignore[assignment]

    with pytest.raises(PublishError, match="校验失败"):
        await svc.execute(job.id)

    await session.refresh(job)
    assert job.state == "ROLLED_BACK"
    assert fake.model is not None
    assert fake.model["name"] == "Seed"
    assert {p["name"] for p in fake.model["points"]} == {"A", "B"}
