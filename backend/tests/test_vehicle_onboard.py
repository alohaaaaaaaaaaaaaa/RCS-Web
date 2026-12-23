"""车辆接入：Broker 上发现的车 → 登记进内核模型，地图和已有车辆保持不变。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.application.fleet.discovery import VdaBinding, VdaDiscovery, get_discovery, set_discovery
from app.application.fleet.service import FleetError, FleetService
from tests.fakes import FakeKernel
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401  (fixture 复用)

SAFE_STATE = {
    "manufacturer": "acme", "serialNumber": "1", "errors": [],
    "operatingMode": "AUTOMATIC", "safetyState": {"eStop": "NONE", "fieldViolation": False},
    "driving": False, "lastNodeId": "A",
    "nodeStates": [], "edgeStates": [], "actionStates": [],
}
VDA = "org.opentcs.commadapter.vehicle.vda5050.CommAdapterFactoryImpl"


async def _login(client) -> dict:
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _model() -> dict:
    return {
        "name": "Plant",
        "points": [{"name": "A"}, {"name": "B"}],
        "paths": [],
        "vehicles": [
            {
                "name": "V1",
                "maxVelocity": 800,
                "envelopeKey": "env",
                "properties": [
                    {"name": "tcs:preferredAdapterClass", "value": VDA},
                    {"name": "vda5050:manufacturer", "value": "acme"},
                    {"name": "vda5050:serialNumber", "value": "1"},
                    {"name": "vda5050:deviationXY", "value": "0.5"},
                ],
            }
        ],
    }


class ReportingDiscovery(VdaDiscovery):
    """Simulate a device whose pause survives a kernel model replacement."""

    paused = False

    def stationary_state(self, binding, since):
        self.record("uagv", "v2", "acme", "1", "state", {
            **SAFE_STATE,
            "timestamp": datetime.now(UTC).isoformat(),
            "paused": self.paused,
        })
        return super().stationary_state(binding, since)


@pytest.fixture(autouse=True)
def reports(monkeypatch):
    def simulate(command, paused):
        async def send(kernel, name):
            await command(kernel, name)
            discovery = get_discovery()
            if isinstance(discovery, ReportingDiscovery) and name == "V1":
                discovery.paused = paused
        return send

    monkeypatch.setattr(FakeKernel, "pause_vehicle", simulate(FakeKernel.pause_vehicle, True))
    monkeypatch.setattr(FakeKernel, "resume_vehicle", simulate(FakeKernel.resume_vehicle, False))
    discovery = _discovery()
    set_discovery(discovery)
    yield discovery
    set_discovery(None)


def _discovery() -> VdaDiscovery:
    d = ReportingDiscovery("localhost", 1883)
    d.connected = True
    d.record("uagv", "v2", "acme", "1", "state", {"version": "2.0.0", "lastNodeId": "A"})
    d.record(
        "uagv", "v2", "acme", "2", "state",
        {**SAFE_STATE, "serialNumber": "2", "version": "2.0.0", "lastNodeId": "B",
         "agvPosition": {"x": 1, "y": 2, "theta": 0, "mapId": "hall", "positionInitialized": True},
         "timestamp": datetime.now(UTC).isoformat(), "paused": False, "driving": False},
    )
    return d


async def test_discovered_marks_pending_and_registered(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    set_discovery(_discovery())
    try:
        r = await client.get("/api/integration/vda5050/discovered", headers=headers)
    finally:
        set_discovery(None)
    assert r.status_code == 200, r.text
    rows = {v["serial_number"]: v for v in r.json()["vehicles"]}
    assert rows["1"]["registered_as"] == "V1"
    assert rows["2"]["registered_as"] is None
    assert rows["2"]["node_known"] is True
    assert rows["2"]["map_id"] == "hall"


def _adopt_new_vehicle(kernel, discovery, *, position="B", report="B", paused=False):
    put = kernel.put_plant_model

    async def attach(model):
        await put(model)
        if any(v["name"] == "AGV-02" for v in model["vehicles"]):
            kernel.vehicles.append({
                "name": "AGV-02", "state": "IDLE", "currentPosition": position,
                "paused": False, "integrationLevel": "TO_BE_RESPECTED",
            })

    kernel.put_plant_model = attach
    read = kernel.list_vehicles

    async def list_with_report():
        if len(kernel.vehicles) == 2:
            discovery.record("uagv", "v2", "acme", "2", "state", {
                **SAFE_STATE, "serialNumber": "2",
                "timestamp": datetime.now(UTC).isoformat(), "lastNodeId": report,
                "paused": paused, "driving": False,
            })
        return await read()

    kernel.list_vehicles = list_with_report


async def test_onboard_adds_vehicle_and_keeps_others(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    discovery = _discovery()
    _adopt_new_vehicle(kernel, discovery)
    set_discovery(discovery)
    try:
        r = await client.post(
            "/api/integration/vda5050/onboard",
            headers=headers,
            json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2", "version": "2.0"},
        )
    finally:
        set_discovery(None)
    assert r.status_code == 200, r.text
    assert r.json()["position_adopted"] and r.json()["utilized"]
    assert r.json()["warning"] is None
    names = [v["name"] for v in kernel.model["vehicles"]]
    assert names == ["V1", "AGV-02"]
    new = kernel.model["vehicles"][1]
    props = {p["name"]: p["value"] for p in new["properties"]}
    assert props["vda5050:serialNumber"] == "2"
    assert props["vda5050:mapId"] == "hall"  # 车自己上报的地图
    assert props["vda5050:deviationXY"] == "0.5"  # 调校参数沿用同类车
    assert new["maxVelocity"] == 800
    assert kernel.model["points"] == _model()["points"]
    assert ("V1", "TO_BE_UTILIZED") in kernel.integration_levels
    assert ("AGV-02", "TO_BE_UTILIZED") in kernel.integration_levels


@pytest.mark.parametrize("point_override", [False, True])
async def test_onboard_applies_point_map_before_vehicle_default(point_override):
    kernel = FakeKernel()
    kernel.model = _model()
    if point_override:
        kernel.model["points"][1]["properties"] = [{"name": "vda5050:mapId", "value": "hall"}]
    register = FleetService(kernel).onboard(
        "AGV-02", manufacturer="acme", serial="2", version="2.0",
        interface_name="uagv", map_id="elsewhere",
    )
    if point_override:
        await register
        assert len(kernel.puts) == 1
    else:
        with pytest.raises(FleetError, match="地图编号不符"):
            await register
        assert not kernel.puts and not kernel.paused


async def test_onboard_rejects_duplicates(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    url = "/api/integration/vda5050/onboard"
    set_discovery(_discovery())

    async def post(name: str, serial: str):
        body = {"name": name, "manufacturer": "acme", "serial_number": serial}
        return await client.post(url, headers=headers, json=body)

    try:
        r = await post("X", "1")
        assert "V1" in r.json()["detail"]
        assert (await post("V1", "9")).status_code == 409
        assert (await post("bad name", "9")).status_code == 409
    finally:
        set_discovery(None)
    assert kernel.puts == []


async def test_onboard_restores_model_when_put_fails(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    kernel.vehicles[0].update(paused=False, integrationLevel="TO_BE_UTILIZED")
    kernel.fail_puts = 1
    set_discovery(_discovery())
    try:
        r = await client.post(
            "/api/integration/vda5050/onboard",
            headers=headers,
            json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
        )
    finally:
        set_discovery(None)
    assert r.status_code == 409, r.text
    assert kernel.fail_puts == 0 and kernel.puts == [_model()]
    assert [v["name"] for v in kernel.model["vehicles"]] == ["V1"]
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


@pytest.mark.parametrize("kind", ["Park", "Charge"])
async def test_inflight_auto_orders_block_fleet_writes(kind) -> None:
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.orders["auto"] = {"name": "auto", "state": "BEING_PROCESSED", "type": kind}
    with pytest.raises(FleetError, match="订单在执行"):
        await FleetService(kernel, quiesce_timeout_s=0).onboard(
            "AGV-02", manufacturer="acme", serial="2", version="2.0",
            interface_name="uagv", map_id="hall",
        )
    assert not kernel.puts and not kernel.paused


@pytest.mark.parametrize("lost_response", [None, "create", "trigger"])
async def test_remove_and_test_drive(api, db, lost_response) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    model = _model()
    model["paths"] = [
        {"name": "A-B", "srcPointName": "A", "destPointName": "B"},
    ]
    kernel.model = model
    kernel.vehicles = [
        {"name": "V1", "currentPosition": "A", "state": "IDLE", "paused": False,
         "integrationLevel": "TO_BE_UTILIZED"}
    ]
    if lost_response == "create":
        create = kernel.create_transport_order

        async def lose_create(name, payload):
            await create(name, payload)
            raise TimeoutError

        kernel.create_transport_order = lose_create
    elif lost_response == "trigger":
        async def lose_trigger():
            raise TimeoutError

        kernel.trigger_dispatcher = lose_trigger
    r = await client.post("/api/integration/vda5050/vehicles/V1/test-drive", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["to"] == "B"
    assert r.json()["dispatch_pending"] == (lost_response == "trigger")
    assert len(kernel.orders) == 1
    order = kernel.orders[r.json()["order"]]
    assert order["payload"]["intendedVehicle"] == "V1"

    kernel.vehicles[0]["transportOrder"] = r.json()["order"]
    r = await client.delete("/api/integration/vda5050/vehicles/V1", headers=headers)
    assert r.status_code == 409  # 有任务时拒绝

    kernel.vehicles[0]["transportOrder"] = None
    order["state"] = "FINISHED"
    r = await client.delete("/api/integration/vda5050/vehicles/V1", headers=headers)
    assert r.status_code == 200, r.text
    assert kernel.model["vehicles"] == []
    assert not kernel.paused
    assert kernel.integration_levels == [("V1", "TO_BE_RESPECTED")]


@pytest.mark.parametrize("offline", [False, True])
async def test_resync_readback_and_audit(api, db, offline):  # noqa: F811
    client, kernel = api
    _, factory = db
    async with factory() as session:
        await seed_user_and_site(session)
    headers = await _login(client)
    kernel.model = _model()
    kernel.vehicles[0].update(paused=False, integrationLevel="TO_BE_UTILIZED")
    reads = 0

    async def read_position(name):
        nonlocal reads
        reads += 1
        if offline:
            raise TimeoutError("vehicle offline")
        return {"name": name, "currentPosition": "A" if reads > 1 else None}

    kernel.get_vehicle = read_position
    r = await client.post("/api/vehicles/V1/resync", headers=headers)
    assert r.status_code == (502 if offline else 200)
    if not offline:
        assert r.json()["position_adopted"] and r.json()["currentPosition"] == "A"
    assert len(kernel.puts) == 1
    audit = (await client.get("/api/audit?action=vehicle.resync", headers=headers)).json()
    assert len(audit) == 1 and audit[0]["ok"] == (not offline)


async def test_route_query_maps_locations_to_points(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    model = _model()
    model["locations"] = [{"name": "Dock", "links": [{"pointName": "B"}]}]
    kernel.model = model
    r = await client.post(
        "/api/vehicles/V1/routes",
        headers=headers,
        json={"destinations": ["Dock", "A"], "source": "A"},
    )
    assert r.status_code == 200, r.text
    routes = r.json()["routes"]
    assert [x["destination"] for x in routes] == ["Dock", "A"]
    assert routes[0]["point"] == "B"
    assert kernel.route_queries == [("V1", ["B", "A"], "A")]


async def test_route_distance_uses_selected_paths_only_when_complete(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, factory = db
    async with factory() as session:
        await seed_user_and_site(session)
    kernel.model = _model()
    kernel.model["points"].extend([{"name": "C"}, {"name": "D"}])
    kernel.model["paths"] = [
        {"name": "out", "srcPointName": "A", "destPointName": "B", "length": 5000},
        {"name": "back", "srcPointName": "B", "destPointName": "A", "length": 8000},
        {"name": "other", "srcPointName": "A", "destPointName": "B", "length": 9000},
        {"name": "reverse", "srcPointName": "C", "destPointName": "B", "length": 2500,
         "maxReverseVelocity": 1000},
    ]
    first = {"sourcePoint": "A", "destinationPoint": "B", "path": "out"}
    kernel.compute_routes = AsyncMock(return_value=[
        {"destinationPoint": "C", "costs": 42, "steps": [
            first, {"sourcePoint": "B", "destinationPoint": "C", "path": "reverse"},
        ]},
        {"destinationPoint": "D", "costs": 84, "steps": [
            first, {"sourcePoint": "B", "destinationPoint": "D"},
        ]},
    ])
    response = await client.post(
        "/api/vehicles/V1/routes",
        headers=await _login(client),
        json={"destinations": ["C", "D"], "source": "A"},
    )
    assert response.status_code == 200, response.text
    complete, incomplete = response.json()["routes"]
    assert complete["length_mm"] == 7500
    assert complete["costs"] == 42
    assert complete["points"] == ["A", "B", "C"]
    assert "length_mm" not in incomplete


async def test_onboard_rejects_unseen_vehicle(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    set_discovery(None)
    try:
        r = await client.post(
            "/api/integration/vda5050/onboard",
            headers=headers,
            json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
        )
    finally:
        set_discovery(None)
    assert r.status_code == 409, r.text
    assert "未在 Broker 上出现" in r.json()["detail"]
    assert kernel.puts == []


async def test_fleet_pause_must_be_confirmed_before_put(monkeypatch):
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()

    async def ignore_pause(name):
        pass

    kernel.pause_vehicle = ignore_pause
    with pytest.raises(FleetError, match="暂停"):
        await FleetService(kernel).resync("V1")
    assert kernel.puts == []


async def test_fleet_resync_restores_operator_paused_state(reports):
    reports.paused = True
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0]["paused"] = True
    original_put = kernel.put_plant_model

    async def reset_pauses(model):
        await original_put(model)
        kernel.vehicles[0]["paused"] = False

    kernel.put_plant_model = reset_pauses
    await FleetService(kernel).resync("V1")
    assert kernel.vehicles[0]["paused"] is True
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


@pytest.mark.parametrize("paused", [False, True])
async def test_remove_withdraws_dispatch_without_touching_device_pause(reports, paused):
    kernel = FakeKernel()
    kernel.model = _model()
    vehicle = kernel.vehicles[0]
    reports.paused = paused
    vehicle["properties"] = {"vda5050:paused": str(paused).lower()}
    kernel.resume_vehicle = AsyncMock()
    put = kernel.put_plant_model

    async def remove(model):
        assert vehicle["integrationLevel"] == "TO_BE_RESPECTED"
        assert not vehicle["paused"] and reports.paused is paused
        await put(model)
        kernel.vehicles.clear()

    kernel.put_plant_model = remove
    await FleetService(kernel).remove("V1")
    assert not kernel.model["vehicles"] and not kernel.paused
    assert reports.paused is paused
    kernel.resume_vehicle.assert_not_called()


@pytest.mark.parametrize("failure", ["ignored-level", "new-order", "rejected-put"])
async def test_remove_failure_restores_eligibility_only_after_safe_readback(
    failure, monkeypatch, reports,
):
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    set_level = kernel.set_integration_level

    async def isolate(name, level):
        if failure == "ignored-level":
            return
        await set_level(name, level)
        if failure == "new-order" and level == "TO_BE_RESPECTED":
            kernel.orders["other"] = {"name": "other", "state": "ACTIVE"}

    kernel.set_integration_level = isolate
    kernel.fail_puts = int(failure == "rejected-put")
    with pytest.raises(FleetError, match="等级核对失败|在途订单|写入调度内核失败"):
        await FleetService(kernel).remove("V1")
    assert kernel.model == _model()
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"
    assert not reports.paused and not kernel.vehicles[0]["paused"]
    if failure != "rejected-put":
        assert not kernel.puts and not kernel.paused


@pytest.mark.parametrize("operation", ["resync", "onboard", "rollback", "legacy"])
async def test_unowned_device_pause_survives_fleet_change(reports, operation):
    from app.application.fleet.model_state import restore_states

    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0]["properties"] = {"vda5050:paused": "true"}
    reports.paused = True
    kernel.resume_vehicle = AsyncMock()
    svc = FleetService(kernel)
    if operation == "onboard":
        await svc.onboard(
            "V2", manufacturer="acme", serial="2", version="2.0",
            interface_name="uagv", map_id="hall",
        )
    elif operation == "legacy":
        await restore_states(kernel, {"V1": {"paused": False, "level": "TO_BE_UTILIZED"}})
        assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_RESPECTED"
    elif operation == "rollback":
        kernel.fail_puts = 1
        with pytest.raises(FleetError, match="写入调度内核失败"):
            await svc.resync("V1")
    else:
        await svc.resync("V1")
    assert reports.paused and not kernel.vehicles[0]["paused"]
    assert not kernel.paused
    kernel.resume_vehicle.assert_not_called()


@pytest.mark.parametrize("operation", ["resync", "remove"])
async def test_conflicting_device_evidence_blocks_model_change(monkeypatch, operation):
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0]["properties"] = {"vda5050:paused": "true"}
    kernel.resume_vehicle = AsyncMock()
    with pytest.raises(FleetError, match="车端停稳"):
        await getattr(FleetService(kernel), operation)("V1")
    assert not kernel.puts and not kernel.paused and not kernel.integration_levels
    kernel.resume_vehicle.assert_not_called()


async def test_new_manual_pause_while_preparing_never_becomes_owned(monkeypatch, reports):
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.resume_vehicle = AsyncMock()
    read = reports.stationary_state

    def operator_pauses(binding, since):
        sample = read(binding, since)
        reports.paused = True
        read(binding, since)
        return sample

    monkeypatch.setattr(reports, "stationary_state", operator_pauses)
    with pytest.raises(FleetError, match="无法安全临时暂停"):
        await FleetService(kernel).resync("V1")
    assert reports.paused and not kernel.puts and not kernel.paused
    kernel.resume_vehicle.assert_not_called()


async def test_fleet_rollback_failure_does_not_reenable_dispatch():
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.fail_puts = 2
    with pytest.raises(FleetError, match="回滚失败"):
        await FleetService(kernel).resync("V1")
    assert kernel.vehicles[0]["paused"] is True
    assert kernel.integration_levels == []


@pytest.mark.parametrize("field", ["paused", "integrationLevel"])
async def test_fleet_missing_vehicle_state_aborts_before_pause(field):
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0].update(paused=True, integrationLevel="TO_BE_RESPECTED")
    del kernel.vehicles[0][field]
    with pytest.raises(FleetError, match="未知"):
        await FleetService(kernel).resync("V1")
    assert kernel.paused == [] and kernel.puts == [] and kernel.integration_levels == []


async def test_fleet_waits_for_level_readback_after_request(monkeypatch, reports):
    reports.paused = True
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_POLL_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0].update(paused=True, integrationLevel="TO_BE_UTILIZED")
    reads = 0

    async def delayed_read():
        nonlocal reads
        if kernel.integration_levels:
            reads += 1
            if reads == 1:
                return [{**kernel.vehicles[0], "integrationLevel": "TO_BE_RESPECTED"}]
        return list(kernel.vehicles)

    kernel.list_vehicles = delayed_read
    await FleetService(kernel).resync("V1")
    assert reads == 2 and kernel.integration_levels == [("V1", "TO_BE_UTILIZED")]


async def test_fleet_checks_operator_pause_again_after_level_change(monkeypatch, reports):
    reports.paused = True
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0].update(paused=True, integrationLevel="TO_BE_UTILIZED")
    original = kernel.set_integration_level

    async def reset_pause(name, level):
        await original(name, level)
        kernel.vehicles[0]["paused"] = False

    kernel.set_integration_level = reset_pause
    with pytest.raises(FleetError, match="暂停状态核对失败.*V1"):
        await FleetService(kernel).resync("V1")


@pytest.mark.parametrize("update", [
    {"timestamp": "2000-01-01T00:00:00Z"}, {"timestamp": None},
    {"paused": False}, {"driving": True}, {"lastNodeId": None},
])
async def test_stale_or_moving_reports_never_authorize_write(monkeypatch, update):
    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    monkeypatch.setattr("app.application.fleet.model_state.RESTORE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    discovery = VdaDiscovery("localhost", 1883)
    discovery.connected = True
    set_discovery(discovery)
    original_pause = kernel.pause_vehicle
    read = kernel.list_vehicles

    async def fresh_until_pause():
        if not kernel.paused:
            await asyncio.sleep(0.001)
            discovery.record("uagv", "v2", "acme", "1", "state", {
                **SAFE_STATE, "timestamp": datetime.now(UTC).isoformat(), "paused": False,
            })
        return await read()

    async def pause(name):
        await original_pause(name)
        discovery.record("uagv", "v2", "acme", "1", "state", {
            **SAFE_STATE,
            "lastNodeId": "A", "timestamp": datetime.now(UTC).isoformat(),
            "paused": True, "driving": False, **update,
        })

    kernel.pause_vehicle = pause
    kernel.list_vehicles = fresh_until_pause
    kernel.resume_vehicle = AsyncMock()
    with pytest.raises(FleetError, match="车端暂停状态或位置恢复未确认"):
        await FleetService(kernel).resync("V1")
    assert kernel.paused and not kernel.puts
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_RESPECTED"
    kernel.resume_vehicle.assert_not_called()


async def test_missing_kernel_position_can_be_restored_by_new_stationary_report():
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0]["currentPosition"] = None
    put = kernel.put_plant_model

    async def adopt_position(model):
        await put(model)
        kernel.vehicles[0]["currentPosition"] = "A"

    kernel.put_plant_model = adopt_position
    await FleetService(kernel).resync("V1")
    assert len(kernel.puts) == 1


async def test_kernel_and_vehicle_must_agree_before_fleet_write():
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0]["currentPosition"] = "B"
    with pytest.raises(FleetError, match="位置不一致"):
        await FleetService(kernel).resync("V1")
    assert not kernel.puts


async def test_withdrawn_but_executing_prevents_fleet_write():
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.orders["O"] = {"name": "O", "state": "WITHDRAWN"}
    kernel.vehicles[0].update(state="EXECUTING", transportOrder="O", paused=True)
    with pytest.raises(FleetError, match="停稳"):
        await FleetService(kernel).resync("V1")
    assert not kernel.puts


@pytest.mark.parametrize("update", [
    {"transportOrder": None}, {"transportOrder": "another"}, {"state": "EXECUTING"},
    {"paused": False}, {"driving": True}, {"currentPosition": "B"},
])
async def test_stale_order_release_requires_same_paused_stationary_vehicle(update):
    from app.application.fleet.model_state import VehicleStateError, verify_paused_order_vehicle

    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0].update(transportOrder="O", paused=True)
    kernel.vehicles[0].update(update)
    with pytest.raises(VehicleStateError):
        await verify_paused_order_vehicle(kernel, "V1", "O")
    assert kernel.paused == [] and kernel.withdrawn == []


async def test_stale_order_release_requires_independent_vehicle_confirmation(monkeypatch, reports):
    reports.paused = True
    from app.application.fleet.model_state import VehicleStateError, verify_paused_order_vehicle

    monkeypatch.setattr("app.application.fleet.model_state.PAUSE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0].update(transportOrder="O", procState="PROCESSING_ORDER", paused=True)
    await verify_paused_order_vehicle(kernel, "V1", "O")
    set_discovery(None)
    with pytest.raises(VehicleStateError, match="车端停稳"):
        await verify_paused_order_vehicle(kernel, "V1", "O")
    assert kernel.paused == [] and kernel.withdrawn == []


async def test_resync_explicitly_resumes_even_after_kernel_pause_reset():
    kernel = FakeKernel()
    kernel.model = _model()
    put = kernel.put_plant_model
    resume = kernel.resume_vehicle
    resumed = []

    async def reset_pause(model):
        await put(model)
        kernel.vehicles[0]["paused"] = False

    async def record_resume(name):
        resumed.append(name)
        assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_RESPECTED"
        await resume(name)

    kernel.put_plant_model = reset_pause
    kernel.resume_vehicle = record_resume
    await FleetService(kernel).resync("V1")
    assert resumed == ["V1"]
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_UTILIZED"


@pytest.mark.parametrize("failure", ["mqtt", "position", "adapter"])
async def test_vda_recovery_must_be_confirmed_before_dispatch(monkeypatch, failure):
    monkeypatch.setattr("app.application.fleet.model_state.RESTORE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    put = kernel.put_plant_model

    async def reset_pause(model):
        await put(model)
        kernel.vehicles[0]["paused"] = False
        if failure == "mqtt":
            set_discovery(None)
        elif failure == "position":
            kernel.vehicles[0]["currentPosition"] = None
        else:
            kernel.vehicles[0]["properties"] = {"vda5050:paused": "true"}

    kernel.put_plant_model = reset_pause
    with pytest.raises(FleetError, match="车端暂停状态或位置恢复未确认"):
        await FleetService(kernel).resync("V1")
    assert kernel.vehicles[0]["paused"] is True
    assert kernel.vehicles[0]["integrationLevel"] == "TO_BE_RESPECTED"
    assert not kernel.integration_levels


@pytest.mark.parametrize("problem", ["wrong-map", "delayed", "fault", "none"])
async def test_restore_only_admits_fresh_ready_evidence_on_current_map(monkeypatch, problem):
    from app.application.fleet.model_state import VehicleStateError, restore_states

    monkeypatch.setattr("app.application.fleet.model_state.RESTORE_TIMEOUT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.model["points"][0]["properties"] = [{"name": "vda5050:mapId", "value": "hall"}]
    kernel.vehicles[0].update(paused=True, integrationLevel="TO_BE_RESPECTED")
    d = VdaDiscovery("localhost", 1883)
    d.connected = True
    set_discovery(d)
    saved = {"V1": {
        "paused": False, "level": "TO_BE_UTILIZED", "vda_key": "uagv/v2/acme/1", "node": "A",
        "device_paused": False, "pause_owned": True,
    }}
    read = kernel.list_vehicles

    async def report_before_resume():
        if kernel.vehicles[0]["paused"]:
            # Let the simulated report follow the read request by a distinct
            # clock tick. The device timestamp has microsecond precision.
            await asyncio.sleep(0.001)
            d.record("uagv", "v2", "acme", "1", "state", {
                **SAFE_STATE, "paused": True, "timestamp": datetime.now(UTC).isoformat(),
            })
        return await read()

    kernel.list_vehicles = report_before_resume
    resume = kernel.resume_vehicle

    async def resume_with_packet(name):
        await resume(name)
        await asyncio.sleep(0.001)
        stamp = datetime.now(UTC) - timedelta(seconds=1 if problem == "delayed" else 0)
        d.record("uagv", "v2", "acme", "1", "state", {
            **SAFE_STATE, "paused": False, "timestamp": stamp.isoformat(),
            "agvPosition": {
                "x": 0, "y": 0, "theta": 0, "positionInitialized": True,
                "mapId": "other" if problem == "wrong-map" else "hall",
            },
            "errors": [{"errorLevel": "FATAL"}] if problem == "fault" else [],
        })

    kernel.resume_vehicle = AsyncMock(side_effect=resume_with_packet)
    if problem == "none":
        await restore_states(kernel, saved)
        assert kernel.integration_levels == [("V1", "TO_BE_UTILIZED")]
    else:
        with pytest.raises(VehicleStateError, match="恢复未确认"):
            await restore_states(kernel, saved)
        assert kernel.vehicles[0]["paused"] and not kernel.integration_levels
    kernel.resume_vehicle.assert_awaited_once_with("V1")


@pytest.mark.parametrize("update", [
    {"timestamp": "2000-01-01T00:00:00Z"}, {"timestamp": None},
    {"paused": True}, {"paused": None}, {"errors": [{"errorLevel": "FATAL"}]},
])
def test_dispatch_readiness_requires_current_nonfatal_unpaused_state(update):
    d = VdaDiscovery("localhost", 1883)
    d.connected = True
    key = "uagv/v2/acme/1"
    state = {**SAFE_STATE, "paused": False, "timestamp": datetime.now(UTC).isoformat()}
    d.record("uagv", "v2", "acme", "1", "state", state)
    assert d.dispatch_ready(VdaBinding(key, "A", "", {}))
    d.record("uagv", "v2", "acme", "1", "state", {
        **state, "timestamp": datetime.now(UTC).isoformat(), **update,
    })
    assert not d.dispatch_ready(VdaBinding(key, "A", "", {}))


def test_retained_or_disconnected_state_cannot_enable_dispatch():
    from types import SimpleNamespace

    d = VdaDiscovery("localhost", 1883)
    d.connected = True
    key = "uagv/v2/acme/1"
    state = {**SAFE_STATE, "paused": False, "timestamp": datetime.now(UTC).isoformat()}
    msg = SimpleNamespace(topic=f"{key}/state", retain=True, payload=json.dumps(state).encode())
    d._on_message(None, None, msg)
    assert not d.dispatch_ready(VdaBinding(key, "A", "", {}))
    msg.retain = False
    d._on_message(None, None, msg)
    assert d.dispatch_ready(VdaBinding(key, "A", "", {}))
    d._on_disconnect(None, None, None, 0)
    d.connected = True
    assert not d.dispatch_ready(VdaBinding(key, "A", "", {}))


@pytest.mark.parametrize(("update", "detail"), [
    ({"lastNodeId": "A"}, "已被车辆 V1 占用"),
    ({"lastNodeId": "X"}, "不在地图中"),
    ({"driving": True}, "缺少最新停稳"),
    ({"timestamp": None}, "缺少最新停稳"),
])
async def test_onboard_blocks_invalid_new_vehicle_before_put(api, db, update, detail):  # noqa: F811
    client, kernel = api
    _, factory = db
    async with factory() as session:
        await seed_user_and_site(session)
    kernel.model = _model()
    d = _discovery()
    d.record("uagv", "v2", "acme", "2", "state", {
        **SAFE_STATE, "serialNumber": "2",
        "timestamp": datetime.now(UTC).isoformat(), "lastNodeId": "B",
        "paused": False, "driving": False, **update,
    })
    set_discovery(d)
    response = await client.post(
        "/api/integration/vda5050/onboard", headers=await _login(client),
        json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
    )
    assert response.status_code == 409 and detail in response.json()["detail"]
    assert not kernel.puts
    assert kernel.vehicles[0]["paused"] is False


@pytest.mark.parametrize(("position", "reported", "paused", "expected"), [
    (None, "B", False, "未采纳"), ("A", "A", False, "已被车辆 V1 占用"),
    ("B", "A", False, "点位一致"), ("B", "B", True, "已暂停"),
])
async def test_onboard_delays_dispatch_until_position_safe(  # noqa: F811
    api, db, monkeypatch, position, reported, paused, expected,  # noqa: F811
):
    monkeypatch.setattr("app.application.fleet.activation.ADOPTION_WAIT_S", 0)
    client, kernel = api
    _, factory = db
    async with factory() as session:
        await seed_user_and_site(session)
    headers = await _login(client)
    kernel.model = _model()
    d = _discovery()
    _adopt_new_vehicle(kernel, d, position=position, report=reported, paused=paused)
    set_discovery(d)
    response = await client.post(
        "/api/integration/vda5050/onboard", headers=headers,
        json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] and not response.json()["utilized"]
    assert expected in response.json()["warning"]
    assert ("AGV-02", "TO_BE_UTILIZED") not in kernel.integration_levels
    url = "/api/vehicles/AGV-02/integrationLevel"
    r = await client.post(url, headers=headers, json={"level": "TO_BE_UTILIZED"})
    assert r.status_code == 409 and expected in r.json()["detail"]
    assert ("AGV-02", "TO_BE_UTILIZED") not in kernel.integration_levels
    # Recovery after restoring both reports must not require removing the vehicle.
    kernel.vehicles[-1]["currentPosition"] = "B"
    kernel.list_vehicles = FakeKernel.list_vehicles.__get__(kernel)
    set_discovery(_discovery())
    r = await client.post(url, headers=headers, json={"level": "TO_BE_UTILIZED"})
    assert r.status_code == 200, r.text
    assert kernel.vehicles[-1]["integrationLevel"] == "TO_BE_UTILIZED"


async def test_unconfirmed_activation_reverts_to_respected(monkeypatch):
    from app.application.fleet.activation import set_checked_level
    from app.application.fleet.model_state import VehicleStateError

    monkeypatch.setattr("app.application.fleet.activation.LEVEL_WAIT_S", 0)
    kernel = FakeKernel()
    kernel.model = _model()
    kernel.vehicles[0]["integrationLevel"] = "TO_BE_RESPECTED"
    requests = []

    async def ignored(name, level):
        requests.append(level)

    kernel.set_integration_level = ignored
    with pytest.raises(VehicleStateError, match="只占位"):
        await set_checked_level(kernel, "V1", "TO_BE_UTILIZED")
    assert requests == ["TO_BE_UTILIZED", "TO_BE_RESPECTED"]
