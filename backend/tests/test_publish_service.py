"""发布事务状态机测试（FakeKernel + SQLite）。"""

from __future__ import annotations

import copy
import uuid
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import AuditLog, Map, MapVersion, Site, User
from app.application.maps.service import MapService
from app.application.plant_model.precheck import compile_model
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
            {
                "name": "V1", "currentPosition": "A", "state": "IDLE", "paused": False,
                "integrationLevel": "TO_BE_UTILIZED",
            }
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
        next(v for v in self.vehicles if v["name"] == name)["paused"] = True

    async def resume_vehicle(self, name):
        self.resumed.append(name)
        next(v for v in self.vehicles if v["name"] == name)["paused"] = False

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


async def test_happy_path(session):
    fake = FakeKernel()
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "ACTIVE"
    audit = await session.scalar(select(AuditLog).where(AuditLog.target_id == str(job.id)))
    assert audit.ok and audit.action == "publish.active"
    assert audit.after["version_id"] == str(v.id)
    assert fake.model is not None
    assert {p["name"] for p in fake.model["points"]} == {"A", "B"}
    assert fake.paused == ["V1"]
    assert fake.resumed == ["V1"]


async def test_two_way_draft_stays_compact_across_publish_and_republish(session):
    m = await setup_map(session)
    maps = MapService(session)
    draft = await maps.get_or_create_draft(m.id)
    p = payload()
    p["paths"][0]["returnPathName"] = "B-A"
    p["blocks"] = [{"name": "aisle", "memberNames": ["A-B"]}]
    await maps.save_draft(draft.id, p)
    version = await maps.submit_draft(draft.id, uuid.uuid4())
    assert (await maps.get_or_create_draft(m.id)).payload == p
    assert version.payload["blocks"][0]["memberNames"] == ["A-B", "B-A"]
    assert [path["name"] for path in version.payload["paths"]] == ["A-B", "B-A"]
    assert version.payload["paths"][1]["properties"] == [{"name": "rcs:returnOf", "value": "A-B"}]

    fake = FakeKernel()
    for _ in range(2):
        svc, job = await make_job(session, fake, version)
        await svc.execute(job.id)
        assert job.state == "ACTIVE"
    assert fake.puts == [version.payload, version.payload]


async def test_return_path_collision_with_live_vehicle_aborts_before_pause(session):
    fake = FakeKernel()
    fake.model = payload()
    m = await setup_map(session)
    p = payload()
    p["vehicles"] = []
    p["paths"][0]["returnPathName"] = "V1"
    v = await add_version(session, m, 1, compile_model(p))
    svc, job = await make_job(session, fake, v)
    with pytest.raises(PublishError, match="重名.*V1"):
        await svc.execute(job.id)
    assert job.state == "FAILED" and not fake.paused and not fake.puts


@pytest.mark.parametrize("recovering", [False, True])
async def test_lost_return_marker_triggers_rollback_on_publish_and_recovery(session, recovering):
    m = await setup_map(session)
    p = payload()
    p["paths"][0]["returnPathName"] = "B-A"
    p["paths"][0]["maxVelocity"] = 700
    target = compile_model(p)
    p["paths"][0]["maxVelocity"] = 900
    snapshot = compile_model(p)
    fake = FakeKernel()
    fake.model = copy.deepcopy(snapshot)
    v = await add_version(session, m, 1, target)
    svc, job = await make_job(session, fake, v)
    if recovering:
        job.state = "VERIFYING"
        job.pre_publish_model = {"model": snapshot, "vehicle_states": {}}
        fake.model = copy.deepcopy(target)
        fake.model["paths"][1]["properties"] = []
        await session.commit()
        await svc.recover(job)
    else:
        original_put = fake.put_plant_model

        async def drop_marker(model):
            await original_put(model)
            if len(fake.puts) == 1:
                fake.model["paths"][1]["properties"] = []

        fake.put_plant_model = drop_marker
        with pytest.raises(PublishError, match="校验失败.*B-A"):
            await svc.execute(job.id)
    assert job.state == "ROLLED_BACK" and not job.verify_result["ok"]
    assert fake.puts[-1] == fake.model == snapshot


def test_verify_checks_return_marker_without_comparing_unrelated_properties():
    expected = payload()
    expected["paths"][0]["returnPathName"] = "B-A"
    expected = compile_model(expected)
    fetched = copy.deepcopy(expected)
    outbound, back = fetched["paths"]
    outbound["properties"] = [{"name": "extra", "value": "kernel"}]
    assert PublishService._verify(expected, fetched)["ok"]
    back["properties"][0]["value"] = "other"
    assert not PublishService._verify(expected, fetched)["ok"]
    back["properties"][0]["value"] = "A-B"
    back["properties"] *= 2
    assert not PublishService._verify(expected, fetched)["ok"]
    back["properties"] = []
    assert not PublishService._verify(fetched, expected)["ok"]


@pytest.mark.parametrize("changes", [
    {"length": 2001}, {"layout": {"layerId": 4}},
    {"vehicleEnvelopes": None},
    {"vehicleEnvelopes": [{"key": "agv", "vertices": [{"x": 0, "y": 0}]}]},
    {"peripheralOperations": [{"operation": "open"}]},
    {"properties": [{"name": "rcs:returnOf", "value": "A-B"}, {"name": "x", "value": "y"}]},
])
def test_verify_rejects_one_sided_changes_that_break_a_pair(changes):
    p = payload()
    p["paths"][0]["returnPathName"] = "B-A"
    expected = compile_model(p)
    fetched = copy.deepcopy(expected)
    fetched["paths"][1].update(changes)
    result = PublishService._verify(expected, fetched)
    assert not result["ok"] and "B-A" in result["detail"]


def test_verify_accepts_symmetric_kernel_defaults_and_envelope_order():
    p = payload()
    p["paths"][0]["returnPathName"] = "B-A"
    expected = compile_model(p)
    fetched = copy.deepcopy(expected)
    for path in fetched["paths"]:
        path.update(length=2001, layout={"layerId": 3}, vehicleEnvelopes=[
            {"key": "small", "vertices": []}, {"key": "large", "vertices": []},
        ])
    fetched["paths"][1]["vehicleEnvelopes"].reverse()
    fetched["paths"].reverse()
    assert PublishService._verify(expected, fetched)["ok"]


def test_verify_requires_the_return_curve_to_follow_the_outbound_curve():
    p = payload()
    p["paths"][0].update(returnPathName="B-A", layout={
        "connectionType": "BEZIER_3", "controlPoints": [{"x": 30, "y": 4}, {"x": 75, "y": 9}],
    })
    expected = compile_model(p)
    fetched = copy.deepcopy(expected)
    assert PublishService._verify(expected, fetched)["ok"]
    fetched["paths"][1]["layout"]["controlPoints"].reverse()
    assert not PublishService._verify(expected, fetched)["ok"]


def test_verify_rollback_of_external_snapshot_with_only_one_intact_pair():
    p = payload()
    p["paths"][0]["returnPathName"] = "B-A"
    p["paths"].append({**p["paths"][0], "name": "out", "returnPathName": "back"})
    snapshot = compile_model(p)
    # 第一组在现场已经被独立修改，第二组仍可作为双向连线还原。
    snapshot["paths"][1]["layout"] = {"layerId": 2}
    fetched = copy.deepcopy(snapshot)
    assert PublishService._verify(snapshot, fetched)["ok"]
    fetched["paths"][3]["length"] = 321
    result = PublishService._verify(snapshot, fetched)
    assert not result["ok"] and "back" in result["detail"] and "B-A" not in result["detail"]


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


async def test_vehicle_position_missing_blocks_map_publish(session):
    fake = FakeKernel()
    fake.vehicles[0]["currentPosition"] = "GhostPoint"
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    with pytest.raises(PublishError, match="GhostPoint"):
        await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "FAILED" and not fake.puts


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
        if len(fake.puts) == 2:
            got["points"] = got["points"][:1]
        return got

    fake.get_plant_model = tampered_get  # type: ignore[assignment]

    with pytest.raises(PublishError, match="校验失败"):
        await svc2.execute(job2.id)
    await session.refresh(job2)
    assert job2.state == "ROLLED_BACK"
    # 内核模型应回滚到 v1 的完整两点
    audit = await session.scalar(select(AuditLog).where(AuditLog.target_id == str(job2.id)))
    assert not audit.ok and audit.action == "publish.rolled_back"
    assert audit.after["rollback_to_version_id"] == str(v1.id)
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


async def test_publish_keeps_kernel_vehicles_ignoring_map(session, monkeypatch) -> None:
    """车辆不归地图管：地图里没有车 / 车不一样，发布后内核里的车辆定义保持不变。"""
    fake = FakeKernel()
    discovery = Mock()
    discovery.stationary_state.side_effect = lambda *_: ("A", fake.vehicles[0]["paused"])
    discovery.resume_ready.return_value = "A"
    discovery.confirmed_standstill.return_value = "A"
    monkeypatch.setattr("app.application.fleet.model_state.get_discovery", lambda: discovery)
    vda_vehicle = {
        "name": "V1",
        "maxVelocity": 1500,
        "maxReverseVelocity": 0,
        "properties": [
            {"name": "vda5050:manufacturer", "value": "acme"},
            {"name": "vda5050:serialNumber", "value": "SN-1"},
        ],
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
    assert discovery.confirmed_standstill.call_args.args[0].key == "uagv/v2/acme/SN-1"
    assert fake.resumed == ["V1"]


async def test_first_publish_uses_map_vehicles_when_kernel_has_none(session) -> None:
    fake = FakeKernel()  # 内核还没有模型
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "ACTIVE"
    assert [x["name"] for x in fake.model["vehicles"]] == ["V1"]


@pytest.mark.parametrize("scenario", ["publish", "rollback", "restart"])
async def test_publish_never_releases_a_device_pause_it_cannot_own(
    session, monkeypatch, scenario,
):
    kernel = FakeKernel()
    kernel.model = payload()
    kernel.model["vehicles"][0]["properties"] = [
        {"name": "vda5050:manufacturer", "value": "acme"},
        {"name": "vda5050:serialNumber", "value": "1001"},
    ]
    device_paused = scenario != "restart"
    discovery = Mock()
    discovery.stationary_state.side_effect = lambda *_: ("A", device_paused)
    discovery.confirmed_standstill.return_value = "A"
    discovery.resume_ready.return_value = "A"
    monkeypatch.setattr("app.application.fleet.model_state.get_discovery", lambda: discovery)
    m = await setup_map(session)
    version = await add_version(session, m, 1, {**payload(), "name": "New"})
    svc, job = await make_job(session, kernel, version)
    if scenario == "restart":
        import asyncio

        pause = kernel.pause_vehicle
        put = kernel.put_plant_model

        async def start_pause(name):
            nonlocal device_paused
            await pause(name)
            device_paused = True

        async def interrupted_put(model):
            await put(model)
            kernel.vehicles[0]["paused"] = False
            raise asyncio.CancelledError

        kernel.pause_vehicle = start_pause
        kernel.put_plant_model = interrupted_put
        with pytest.raises(asyncio.CancelledError):
            await svc.execute(job.id)
        await session.refresh(job)
        saved = job.pre_publish_model["vehicle_states"]["V1"]
        assert saved["device_paused"] is False and saved["pause_owned"]
        await svc.recover(job)
        assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_RESPECTED"
    elif scenario == "rollback":
        kernel.fail_puts = 1
        with pytest.raises(PublishError, match="simulated put failure"):
            await svc.execute(job.id)
    else:
        await svc.execute(job.id)
    assert job.state == ("ROLLED_BACK" if scenario == "rollback" else "ACTIVE")
    assert kernel.paused == (["V1"] if scenario == "restart" else [])
    assert device_paused and not kernel.resumed
    assert kernel.vehicles[0]["paused"] is False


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

    async def tampered_get():
        got = await original_get()
        if len(fake.puts) == 1:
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


async def test_timeout_with_active_version_never_rewrites_model(session):
    fake = FakeKernel()
    m = await setup_map(session)
    v1 = await add_version(session, m, 1, payload())
    svc, live = await make_job(session, fake, v1)
    await svc.execute(live.id)
    v2 = await add_version(session, m, 2, {**payload(), "name": "New"})
    svc, job = await make_job(session, fake, v2, timeout=0)
    fake.orders = [{"name": "O1", "state": "BEING_PROCESSED"}]
    with pytest.raises(PublishError, match="静默窗口"):
        await svc.execute(job.id)
    assert live.state == "ACTIVE" and job.state == "FAILED"
    audit = await session.scalar(select(AuditLog).where(AuditLog.target_id == str(job.id)))
    assert not audit.ok and audit.action == "publish.failed" and "静默窗口" in audit.reason
    assert len(fake.puts) == 1
    assert fake.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


@pytest.mark.parametrize("mode", ["rejected", "not_applied"])
async def test_pause_failure_aborts_before_put_and_restores_partial_pause(
    session, monkeypatch, mode
):
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    fake = FakeKernel()
    fake.model = payload()
    fake.model["vehicles"].extend([{"name": "V2"}, {"name": "V3"}])
    fake.vehicles.extend([
        {"name": "V2", "state": "IDLE", "paused": False, "integrationLevel": "TO_BE_RESPECTED"},
        {"name": "V3", "state": "IDLE", "paused": True, "integrationLevel": "TO_BE_RESPECTED"},
    ])
    m = await setup_map(session)
    version = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, version)
    original_pause = fake.pause_vehicle

    async def fail_second(name):
        if name == "V2":
            if mode == "rejected":
                raise RuntimeError("pause rejected")
            return
        await original_pause(name)

    fake.pause_vehicle = fail_second
    with pytest.raises(PublishError, match="暂停"):
        await svc.execute(job.id)
    assert fake.puts == [] and job.state == "FAILED"
    assert fake.resumed == ["V1"]
    assert [v["paused"] for v in fake.vehicles] == [False, False, True]


async def test_operator_pauses_survive_kernel_reset(session):
    fake = FakeKernel()
    fake.vehicles[0]["paused"] = True
    original_put = fake.put_plant_model

    async def reset_pauses(model):
        await original_put(model)
        fake.vehicles[0]["paused"] = False

    fake.put_plant_model = reset_pauses
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    await svc.execute(job.id)
    assert job.state == "ACTIVE"
    assert fake.vehicles[0]["paused"] is True
    assert fake.resumed == [] and fake.paused == ["V1"]
    assert fake.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


async def test_new_order_during_pause_cancels_before_put(session):
    fake = FakeKernel()
    fake.model = payload()
    original = fake.pause_vehicle

    async def add_order(name):
        await original(name)
        fake.orders.append({"name": "O2", "state": "ACTIVE"})

    fake.pause_vehicle = add_order
    m = await setup_map(session)
    version = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, version)
    with pytest.raises(PublishError, match="在途订单"):
        await svc.execute(job.id)
    assert fake.puts == [] and fake.resumed == ["V1"]
    assert job.state == "FAILED"


def test_verify_handles_kernel_numeric_types_and_operation_sets():
    expected = payload()
    expected["points"][0]["position"]["x"] = 31000.0
    expected["locations"][0]["position"]["x"] = 31000.0
    actual = copy.deepcopy(expected)
    actual["points"][0]["position"]["x"] = 31000
    actual["locations"][0]["position"]["x"] = 31000
    actual["locations"][0]["links"][0]["allowedOperations"] = []
    assert PublishService._verify(expected, actual)["ok"]
    actual["locations"][0]["links"][0]["allowedOperations"] = ["LOAD", "UNLOAD"]
    assert not PublishService._verify(expected, actual)["ok"]
    expected["locations"][0]["links"][0]["allowedOperations"] = ["UNLOAD", "LOAD"]
    assert PublishService._verify(expected, actual)["ok"]
    actual["points"][0]["position"]["x"] += 1
    assert not PublishService._verify(expected, actual)["ok"]


async def test_create_job_without_commit_can_roll_back(session):
    from app.adapters.persistence.models import PublishJob

    m = await setup_map(session)
    version = await add_version(session, m, 1, payload())
    _, job = await make_job(session, FakeKernel(), version, commit=False)
    job_id = job.id
    assert job_id is not None
    await session.rollback()
    assert await session.get(PublishJob, job_id) is None


async def test_ignored_level_restore_keeps_job_recoverable_without_republishing(
    session, monkeypatch
):
    from app.application.publish.worker import recover_stale_jobs

    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    m = await setup_map(session)
    version = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, kernel, version)
    original = kernel.set_integration_level

    async def ignored(name, level):
        pass

    kernel.set_integration_level = ignored
    with pytest.raises(PublishError, match="集成等级核对失败.*V1"):
        await svc.execute(job.id)
    await session.refresh(job)
    assert job.state == "VERIFYING" and job.pre_publish_model
    assert "V1" in job.error
    kernel.set_integration_level = original
    assert await recover_stale_jobs(session, kernel, "w2") == 1
    assert job.state == "ACTIVE" and job.error is None
    assert len(kernel.puts) == 1
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


@pytest.mark.parametrize("field", ["paths", "locations"])
def test_verify_rejects_unlocked_resources(field):
    expected = payload()
    expected[field][0]["locked"] = True
    actual = copy.deepcopy(expected)
    actual[field][0]["locked"] = False
    assert not PublishService._verify(expected, actual)["ok"]


def test_verify_checks_block_type_and_members_without_ordering():
    expected = payload()
    expected["blocks"] = [{"name": "Zone", "type": "SINGLE_VEHICLE_ONLY",
                           "memberNames": ["P1", "P2"]}]
    actual = copy.deepcopy(expected)
    actual["blocks"][0]["memberNames"].reverse()
    assert PublishService._verify(expected, actual)["ok"]
    actual["blocks"][0]["memberNames"].pop()
    assert not PublishService._verify(expected, actual)["ok"]
    actual = copy.deepcopy(expected)
    actual["blocks"][0]["type"] = "SAME_DIRECTION_ONLY"
    assert not PublishService._verify(expected, actual)["ok"]


@pytest.mark.parametrize("change", [
    {"state": "EXECUTING"}, {"state": "UNKNOWN"}, {"transportOrder": "O1"},
    {"procState": "PROCESSING_ORDER"}, {"driving": True},
])
async def test_withdrawn_order_never_proves_vehicle_is_stationary(session, change):
    kernel = FakeKernel()
    kernel.model = payload()
    kernel.vehicles[0].update(change, paused=True)
    kernel.orders = [{"name": "O1", "state": "WITHDRAWN", "processingVehicle": "V1"}]
    m = await setup_map(session)
    version = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, kernel, version)
    with pytest.raises(PublishError, match="停稳"):
        await svc.execute(job.id)
    assert not kernel.puts and not kernel.resumed and job.state == "FAILED"


async def test_occupied_point_conflict_blocks_write(session):
    kernel = FakeKernel()
    kernel.model = payload()
    kernel.model["vehicles"].append({"name": "V2"})
    kernel.vehicles.append({**kernel.vehicles[0], "name": "V2"})
    m = await setup_map(session)
    version = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, kernel, version)
    with pytest.raises(PublishError, match="点位.*冲突"):
        await svc.execute(job.id)
    assert not kernel.puts


async def test_legacy_invalid_speeds_rejected_at_execution_even_if_already_queued(session):
    fake = FakeKernel()
    m = await setup_map(session)
    v = await add_version(session, m, 1, payload())
    svc, job = await make_job(session, fake, v)
    closed = payload()
    closed["paths"][0].update(maxVelocity=0, maxReverseVelocity=0)
    v.payload = closed
    await session.commit()
    with pytest.raises(PublishError, match="至少一个方向大于 0"):
        await svc.execute(job.id)
    assert job.state == "FAILED"
    assert not fake.puts and not fake.paused
