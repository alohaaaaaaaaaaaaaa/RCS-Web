"""Manual VDA pause recovery uses fresh telemetry and never re-enables dispatch."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.adapters.persistence.models import AuditLog, RolePermission
from app.application.fleet.discovery import VdaDiscovery, set_discovery
from app.application.fleet.model_state import VehicleStateError
from app.application.fleet.resume import STANDBY, resume_device
from app.core.model_lock import ModelBusyError, order_submission_lock
from tests.fakes import FakeKernel, minimal_payload
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401

URL = "/api/vehicles/V1/resume"
TARGET = {"topic_prefix": "uagv/v2/acme/1", "current_position": "A"}
PROPS = {"vda5050:manufacturer": "acme", "vda5050:serialNumber": "1", "vda5050:mapId": "hall"}
POSE = {"x": 0, "y": 0, "theta": 0, "positionInitialized": True, "mapId": "dock"}


def report(discovery, **changes):
    discovery.record("uagv", "v2", "acme", "1", "state", {
        "timestamp": datetime.now(UTC).isoformat(), "manufacturer": "acme", "serialNumber": "1",
        "lastNodeId": "A", "agvPosition": POSE, "operatingMode": "AUTOMATIC", "errors": [],
        "paused": True, "driving": False, "safetyState": {"eStop": "NONE", "fieldViolation": False},
        "orderId": "last-completed", "nodeStates": [], "edgeStates": [],
        "actionStates": [{"actionType": "startPause", "actionStatus": "FINISHED"}], **changes,
    })


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr("app.application.fleet.resume.RESUME_TIMEOUT_S", 0.0)
    monkeypatch.setattr("app.application.fleet.activation.LEVEL_WAIT_S", 0.0)
    kernel = FakeKernel()
    kernel.model = minimal_payload()
    kernel.model["vehicles"][0]["properties"] = dict(PROPS)
    kernel.model["points"][0]["properties"] = [{"name": "vda5050:mapId", "value": "dock"}]
    kernel.vehicles[0].update(procState="IDLE", properties={**PROPS, "vda5050:paused": "true"})
    discovery = VdaDiscovery("unused", 1883)
    discovery.connected = True
    set_discovery(discovery)
    before = {}
    after = {}

    async def load_model():
        # A real vehicle publishes while the request is in progress.
        report(discovery, **before)
        return kernel.model

    async def stop_pause(name):
        vehicle = kernel.vehicles[0]
        assert name == "V1" and vehicle["integrationLevel"] == STANDBY
        vehicle["paused"] = False
        vehicle["properties"]["vda5050:paused"] = "false"
        report(discovery, **{"paused": False, **after})

    kernel.get_plant_model = AsyncMock(side_effect=load_model)
    kernel.resume_vehicle = AsyncMock(side_effect=stop_pause)
    try:
        yield kernel, discovery, before, after
    finally:
        set_discovery(None)


@pytest_asyncio.fixture
async def operator(api, session, rig, monkeypatch):  # noqa: F811
    from app.core.deps import get_gateway
    from app.main import app

    client, _ = api
    gateway = rig[0]
    monkeypatch.setitem(app.dependency_overrides, get_gateway, lambda: gateway)
    await seed_user_and_site(session)
    login = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login.status_code == 200, login.text
    client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
    return client, gateway


@pytest.mark.parametrize(("kernel_paused", "level"), [
    (False, STANDBY), (True, STANDBY), (False, "TO_BE_UTILIZED"), (True, "TO_BE_UTILIZED"),
])
async def test_resume_paused_device_leaves_vehicle_in_standby(
    operator, session, kernel_paused, level
):
    client, kernel = operator
    kernel.vehicles[0].update(paused=kernel_paused, integrationLevel=level)
    kernel.orders["old"] = {"state": "FINISHED", "processingVehicle": "V1"}
    kernel.orders["other"] = {"state": "BEING_PROCESSED", "processingVehicle": "V2"}
    response = await client.post(URL, json=TARGET)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "vehicle": "V1", "level": STANDBY}
    kernel.resume_vehicle.assert_awaited_once_with("V1")
    assert not kernel.paused and not kernel.puts and not kernel.triggered
    assert kernel.integration_levels == ([] if level == STANDBY else [("V1", STANDBY)])
    audit = await session.scalar(select(AuditLog).where(AuditLog.action == "vehicle.resume"))
    assert audit.ok and audit.actor and audit.target_id == "V1"
    assert audit.before == TARGET and audit.after["level"] == STANDBY
    # A second click after success must not send a second stopPause.
    assert (await client.post(URL, json=TARGET)).status_code == 409
    kernel.resume_vehicle.assert_awaited_once()


async def test_resume_requires_control_permission_and_explicit_binding(operator, session):
    client, kernel = operator
    assert (await client.post(URL, json={})).status_code == 422
    await session.execute(
        delete(RolePermission).where(RolePermission.permission_code == "vehicle:control")
    )
    await session.commit()
    response = await client.post(URL, json=TARGET)
    assert response.status_code == 403 and "vehicle:control" in response.text
    kernel.get_plant_model.assert_not_awaited()
    kernel.resume_vehicle.assert_not_awaited()


async def test_waits_for_new_samples_under_the_exclusive_site_lock(
    operator, rig, monkeypatch, session
):
    client, kernel = operator
    _, discovery, before, _ = rig
    monkeypatch.setattr("app.application.fleet.resume.RESUME_TIMEOUT_S", 1.0)
    monkeypatch.setattr("app.application.fleet.resume.POLL_S", 0.01)
    before["timestamp"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    ready = asyncio.Event()
    sent = asyncio.Event()
    load = kernel.get_plant_model.side_effect

    async def request_started():
        model = await load()
        ready.set()
        return model

    async def resume(name):
        assert kernel.vehicles[0]["integrationLevel"] == STANDBY
        sent.set()

    kernel.get_plant_model.side_effect = request_started
    kernel.resume_vehicle.side_effect = resume
    async with asyncio.timeout(3):
        task = asyncio.create_task(client.post(URL, json=TARGET))
        try:
            await ready.wait()
            kernel.resume_vehicle.assert_not_awaited()
            report(discovery)
            await sent.wait()
            with pytest.raises(ModelBusyError):
                async with order_submission_lock(session):
                    pytest.fail("Order submission entered the recovery window")
            report(discovery, paused=False)
            await asyncio.sleep(0.03)
            assert not task.done()  # The adapter has not yet mirrored the report.
            kernel.vehicles[0]["properties"]["vda5050:paused"] = "false"
            response = await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert response.status_code == 200, response.text
    kernel.resume_vehicle.assert_awaited_once()
    async with order_submission_lock(session):
        assert kernel.vehicles[0]["integrationLevel"] == STANDBY


@pytest.mark.parametrize("change", [
    {"topic_prefix": "uagv/v2/acme/old"}, {"current_position": "B"},
])
async def test_resume_rejects_stale_confirmation_and_audits_failure(operator, change):
    client, kernel = operator
    response = await client.post(URL, json={**TARGET, **change})
    assert response.status_code == 409, response.text
    assert not kernel.integration_levels
    kernel.resume_vehicle.assert_not_awaited()
    entries = (await client.get("/api/audit?action=vehicle.resume")).json()
    assert len(entries) == 1 and not entries[0]["ok"] and entries[0]["reason"]


async def test_failure_to_read_kernel_is_audited_without_details(operator):
    client, kernel = operator
    kernel.get_plant_model.side_effect = TimeoutError("private diagnostic")
    response = await client.post(URL, json=TARGET)
    assert response.status_code == 502 and "private diagnostic" not in response.text
    entries = (await client.get("/api/audit?action=vehicle.resume")).json()
    assert not entries[0]["ok"] and "private diagnostic" not in entries[0]["reason"]
    kernel.resume_vehicle.assert_not_awaited()


@pytest.mark.parametrize("flag,expected", [
    ("true", True), ("FALSE", False), ("unknown", None), (None, None),
])
async def test_device_pause_is_distinct_from_kernel_flag(operator, monkeypatch, flag, expected):
    client, kernel = operator
    monkeypatch.setattr("app.api.vda_onboarding._broker_reachable", AsyncMock(return_value=True))
    kernel.vehicles[0]["properties"]["vda5050:paused"] = flag
    response = await client.get("/api/integration/vda5050/vehicles")
    data = response.json()["vehicles"][0]
    assert data["paused"] is False and data["device_paused"] is expected
    kernel.get_plant_model.assert_not_awaited()


async def test_missing_adapter_flag_can_use_fresh_telemetry(operator, rig, monkeypatch):
    client, kernel = operator
    monkeypatch.setattr("app.api.vda_onboarding._broker_reachable", AsyncMock(return_value=True))
    del kernel.vehicles[0]["properties"]["vda5050:paused"]
    discovery = rig[1]
    report(discovery, agvPosition=None)
    response = await client.get("/api/integration/vda5050/vehicles")
    assert response.json()["vehicles"][0]["device_paused"] is True
    discovery.connected = False
    response = await client.get("/api/integration/vda5050/vehicles")
    assert response.json()["vehicles"][0]["device_paused"] is None


@pytest.mark.parametrize("problem", [
    {"state": "UNKNOWN"}, {"procState": "PROCESSING_ORDER"}, {"procState": None},
    {"transportOrder": "busy"}, {"driving": True}, {"paused": None},
    {"properties": {**PROPS, "vda5050:errors.warning": "orderError"}},
    {"properties": {**PROPS, "vda5050:paused": "false"}},
    {"properties": {**PROPS, "vda5050:serialNumber": "changed"}},
    {"integrationLevel": "TO_BE_NOTICED"}, {"integrationLevel": "TO_BE_IGNORED"},
])
async def test_unsafe_kernel_state_never_sends_a_command(rig, problem):
    kernel = rig[0]
    kernel.vehicles[0].update(problem)
    with pytest.raises(VehicleStateError):
        await resume_device(kernel, "V1", **TARGET)
    assert not kernel.integration_levels
    kernel.resume_vehicle.assert_not_awaited()


@pytest.mark.parametrize("problem", [
    {"lastNodeId": "B"}, {"serialNumber": "other"}, {"agvPosition": {**POSE, "mapId": "hall"}},
    {"paused": False}, {"driving": True}, {"operatingMode": "MANUAL"},
    {"safetyState": {"eStop": "MANUAL", "fieldViolation": False}},
    {"safetyState": {"eStop": "NONE", "fieldViolation": True}},
    {"errors": [{"errorLevel": "FATAL"}]}, {"errors": [{"errorLevel": "WARNING"}]},
    {"nodeStates": [{"nodeId": "A"}]}, {"edgeStates": [{"edgeId": "A-B"}]},
    {"actionStates": [{"actionStatus": "PAUSED"}]}, {"actionStates": None},
])
async def test_unsafe_device_state_never_sends_a_command(rig, problem):
    kernel, _, before, _ = rig
    before.update(problem)
    with pytest.raises(VehicleStateError):
        await resume_device(kernel, "V1", **TARGET)
    assert not kernel.integration_levels
    kernel.resume_vehicle.assert_not_awaited()


@pytest.mark.parametrize("cause", [
    "offline", "old", "occupied", "processingVehicle", "intendedVehicle", "missing", "loopback",
])
async def test_unsafe_binding_or_pending_order_denies_resume(rig, cause):
    kernel, d, before, _ = rig
    if cause == "offline":
        d.connected = False
    elif cause == "old":
        before["timestamp"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif cause == "occupied":
        kernel.vehicles.append({"name": "V2", "currentPosition": "A"})
    elif cause == "missing":
        kernel.model["points"].clear()
    elif cause == "loopback":
        kernel.model["vehicles"][0]["properties"] = {}
    else:
        kernel.orders["busy"] = {"state": "DISPATCHABLE", cause: "V1"}
    with pytest.raises(VehicleStateError):
        await resume_device(kernel, "V1", **TARGET)
    assert not kernel.integration_levels
    kernel.resume_vehicle.assert_not_awaited()


@pytest.mark.parametrize("cause", ["position", "order", "moving", "ignored", "operator-pause"])
async def test_recheck_after_level_change_before_sending_stop_pause(rig, cause):
    kernel, d, _, _ = rig
    set_level = kernel.set_integration_level

    async def change_level(name, level):
        if cause == "ignored":
            return
        await set_level(name, level)
        if cause == "position":
            kernel.vehicles[0]["currentPosition"] = "B"
        if cause == "order":
            kernel.orders["new"] = {"state": "DISPATCHABLE", "intendedVehicle": "V1"}
        if cause == "moving":
            report(d, driving=True)
        if cause == "operator-pause":
            kernel.vehicles[0]["paused"] = True

    kernel.set_integration_level = change_level
    with pytest.raises(VehicleStateError):
        await resume_device(kernel, "V1", **TARGET)
    kernel.resume_vehicle.assert_not_awaited()


@pytest.mark.parametrize("cause", ["kernel", "adapter", "lost-flag", "device", "stale", "motion"])
async def test_resume_needs_post_command_receipts_from_both_sides(rig, cause):
    kernel, _, _, after = rig
    command = kernel.resume_vehicle.side_effect

    async def incomplete(name):
        if cause == "device":
            after.update(paused=True)
        if cause == "motion":
            after.update(driving=True)
        if cause == "stale":
            after.update(timestamp=(datetime.now(UTC) - timedelta(seconds=1)).isoformat())
        await command(name)
        if cause == "kernel":
            kernel.vehicles[0]["paused"] = True
        if cause == "adapter":
            kernel.vehicles[0]["properties"]["vda5050:paused"] = "true"
        if cause == "lost-flag":
            del kernel.vehicles[0]["properties"]["vda5050:paused"]

    kernel.resume_vehicle.side_effect = incomplete
    with pytest.raises(VehicleStateError, match="恢复未获确认"):
        await resume_device(kernel, "V1", **TARGET)
    kernel.resume_vehicle.assert_awaited_once()
    assert kernel.integration_levels == [("V1", STANDBY)]


async def test_lost_http_response_can_be_confirmed_without_repeating_resume(rig):
    kernel = rig[0]
    command = kernel.resume_vehicle.side_effect

    async def lose_response(name):
        await command(name)
        raise TimeoutError

    kernel.resume_vehicle.side_effect = lose_response
    assert await resume_device(kernel, "V1", **TARGET) == STANDBY
    kernel.resume_vehicle.assert_awaited_once()
