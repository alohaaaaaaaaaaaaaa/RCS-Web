"""Admission snapshots, MQTT evidence and fail-closed order preflight."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.adapters.kernel_client.admission import GuardUnavailable, PermitPublisher, check_admission
from app.application.fleet import admission
from app.application.fleet.discovery import VdaBinding, VdaDiscovery
from app.application.fleet.model_state import VdaRegistry, VehicleStateError, _vda_key
from app.core.config import get_settings

BASE = "http://kernel:55200/v1"
KEY = "uagv/v2/acme/1"
BINDING = VdaBinding(KEY, "A", "hall", {})
READY = {"instance": "demo", "ready": True, "protocol": 2, "issuedUs": 123, "startedUs": 1}


def discovery() -> VdaDiscovery:
    d = VdaDiscovery("localhost", 1883)
    d.connected = True
    return d


def report(d, *, age=0, omit=(), **extra):
    payload = {
        "timestamp": (datetime.now(UTC) - timedelta(seconds=age)).isoformat(),
        "manufacturer": "acme", "serialNumber": "1", "errors": [],
        "driving": False, "paused": False, "lastNodeId": "A", "operatingMode": "AUTOMATIC",
        "safetyState": {"eStop": "NONE", "fieldViolation": False}, **extra,
    }
    d.record("uagv", "v2", "acme", "1", "state", {
        k: v for k, v in payload.items() if k not in omit
    })


def test_permits_preserve_remaining_lifetime_and_expire(monkeypatch):
    d = discovery()
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("app.application.fleet.discovery.time.monotonic", clock)
    report(d, age=3, errors=[{"errorLevel": "WARNING"}])
    assert 2900 < d.dispatch_permits(1000)[KEY]["expiresMs"] <= 3000
    clock.return_value = 101.5
    assert 2900 < d.dispatch_permits(2500)[KEY]["expiresMs"] <= 3000
    clock.return_value = 102.0
    assert not d.dispatch_permits(3000) and not d.dispatch_ready(BINDING)
    assert not d.confirmed_standstill(BINDING, 0)


def test_duplicate_reports_neither_revoke_nor_renew_permission(monkeypatch):
    d = discovery()
    clock = Mock(return_value=100.0)
    monkeypatch.setattr("app.application.fleet.discovery.time.monotonic", clock)
    stamp = datetime.now(UTC).isoformat()
    report(d, timestamp=stamp, headerId=1)
    original = d.dispatch_permits(1000)
    change = Mock()
    d.on_admission_change = change
    clock.return_value = 102.0
    for header in (1, 2):
        report(d, timestamp=stamp, headerId=header)
        assert d.dispatch_permits(3000) == original
        assert d.dispatch_ready(BINDING)
        assert d.confirmed_standstill(BINDING, 101.0) is None
    change.assert_not_called()
    clock.return_value = 105.0
    report(d, timestamp=stamp, headerId=3)
    assert not d.dispatch_ready(BINDING)


def test_second_precision_recovers_on_first_confirmable_tick(monkeypatch):
    d = discovery()
    # Command issued halfway through a coarse timestamp. Even a higher header
    # cannot prove when that second's observation was generated.
    second = datetime.now(UTC).replace(microsecond=0)
    epoch = int(second.timestamp()) * 1_000_000_000
    clock = Mock(return_value=100.5)
    wall = Mock(return_value=epoch + 500_000_000)
    monkeypatch.setattr("app.application.fleet.discovery.time.monotonic", clock)
    monkeypatch.setattr("app.application.fleet.discovery.time.time_ns", wall)
    d.require_samples_after(wall.return_value // 1000)
    report(d, timestamp=second.isoformat(), headerId=1, paused=True)
    report(d, timestamp=second.isoformat(), headerId=2)
    assert not d.dispatch_ready(BINDING) and not d.confirmed_standstill(BINDING, 100.5)

    clock.return_value = 101.2
    wall.return_value = epoch + 1_200_000_000
    stamp = (second + timedelta(seconds=1)).isoformat()
    report(d, timestamp=stamp, headerId=3)
    assert d.dispatch_ready(BINDING) and d.confirmed_standstill(BINDING, 100.5) == "A"
    report(d, timestamp=stamp, headerId=4, errors=[{"errorLevel": "FATAL"}])
    assert not d.dispatch_ready(BINDING)
    report(d, timestamp=stamp, headerId=5)
    assert d.dispatch_ready(BINDING)


@pytest.mark.parametrize("headers", [(None, None), (7, 7), (7, 8)])
def test_same_timestamp_fault_revokes_and_replay_does_not_restore(headers):
    d = discovery()
    stamp = datetime.now(UTC).isoformat()
    report(d, timestamp=stamp, headerId=headers[0])
    assert d.dispatch_ready(BINDING)
    report(d, timestamp=stamp, headerId=headers[1], errors=[{"errorLevel": "FATAL"}])
    assert not d.dispatch_ready(BINDING)
    report(d, timestamp=stamp, headerId=headers[0])
    assert not d.dispatch_ready(BINDING)
    report(d)
    assert d.dispatch_ready(BINDING)


@pytest.mark.parametrize("field", ["errors", "manufacturer", "serialNumber"])
def test_missing_required_field_cannot_clear_a_fatal_error(field):
    d = discovery()
    report(d, age=2, errors=[{"errorLevel": "FATAL"}])
    assert not d.dispatch_ready(BINDING)
    report(d, age=1, omit={field})
    assert d.vehicles()[0]["last_node_id"] == "A"
    assert not d.dispatch_permits(0) and not d.confirmed_standstill(BINDING, 0)
    report(d)
    assert d.dispatch_ready(BINDING)


def test_dispatch_and_standstill_need_different_evidence():
    d = discovery()
    report(d, driving=True)
    assert d.dispatch_ready(BINDING) and not d.confirmed_standstill(BINDING, 0)
    assert not d.dispatch_ready(BINDING, stationary=True)
    report(d, paused=True, operatingMode="MANUAL")
    assert d.confirmed_pause(BINDING, 0) == "A" and not d.dispatch_ready(BINDING)
    report(d, errors=[{"errorLevel": "FATAL"}])
    assert d.confirmed_standstill(BINDING, 0) == "A" and not d.dispatch_ready(BINDING)


def test_effective_map_and_position_changes_reach_dispatch_and_standstill():
    d = discovery()
    props = {"vda5050:manufacturer": "acme", "vda5050:serialNumber": "1", "vda5050:mapId": "hall"}
    registry = VdaRegistry({
        "vehicles": [{"name": "V1", "properties": props}],
        "points": [{"name": "A", "properties": [{"name": "vda5050:mapId", "value": "dock"}]}],
    })
    at_dock = registry.binding({"name": "V1", "currentPosition": "A"})
    assert at_dock.key == KEY
    pose = {"positionInitialized": True, "x": 0, "y": 0, "theta": 0}
    report(d, agvPosition={**pose, "mapId": "hall"})
    assert d.dispatch_ready(BINDING) and not d.dispatch_ready(at_dock)
    assert d.confirmed_standstill(at_dock, 0) is None
    change = Mock()
    d.on_admission_change = change
    report(d, agvPosition={**pose, "mapId": "dock"})
    change.assert_called_once()
    assert d.dispatch_ready(at_dock) and not d.dispatch_ready(BINDING)
    assert d.dispatch_permits(0)[KEY]["mapId"] == "dock"
    report(d, agvPosition=pose)
    assert not d.dispatch_permits(0)
    report(d)  # QR-only reports cannot inherit the previous pose's map.
    assert d.dispatch_ready(at_dock) and d.dispatch_ready(BINDING)
    assert d.dispatch_permits(0)[KEY]["mapId"] is None
    report(d, lastNodeId="B")
    assert not d.dispatch_ready(at_dock)


def test_open_tcs_empty_map_default_and_nullable_qr_pose():
    d = discovery()
    binding = VdaRegistry({}).binding({
        "name": "V1", "currentPosition": "A",
        "properties": {"vda5050:manufacturer": "acme", "vda5050:serialNumber": "1"},
    })
    assert binding.vehicle_map == ""
    pose = {"positionInitialized": True, "x": 0, "y": 0, "theta": 0}
    report(d, agvPosition={**pose, "mapId": ""})
    assert d.dispatch_ready(binding) and not d.dispatch_ready(BINDING)
    report(d, agvPosition={**pose, "mapId": "unconfigured"})
    assert not d.dispatch_ready(binding)
    report(d, agvPosition=None)
    assert d.dispatch_ready(binding) and d.dispatch_ready(BINDING)
    report(d, agvPosition=None, lastNodeId="")
    assert not d.dispatch_permits(0)


def test_registry_rejects_identity_and_map_conflicts():
    props = {"vda5050:manufacturer": "acme", "vda5050:serialNumber": "1", "vda5050:mapId": "A"}
    registry = VdaRegistry({"vehicles": [{"name": "V1", "properties": props}]})
    for change in ({"vda5050:serialNumber": "2"}, {"vda5050:mapId": "B"}):
        with pytest.raises(VehicleStateError, match="不一致"):
            registry.binding({"name": "V1", "properties": {**props, **change}})


@pytest.mark.parametrize("reset", ["broker", "vehicle", "kernel"])
def test_late_packet_newer_than_last_known_sample_cannot_cross_session(reset):
    d = discovery()
    report(d, age=3)
    assert d.dispatch_ready(BINDING)
    if reset == "broker":
        d._on_disconnect(None, None, None, 0)
        d._on_connect(Mock(), None, None, 0)
    elif reset == "vehicle":
        for status in ("OFFLINE", "ONLINE"):
            d.record("uagv", "v2", "acme", "1", "connection", {"connectionState": status})
    else:
        d.require_samples_after(time.time_ns() // 1000)
    assert not d.dispatch_ready(BINDING)
    report(d, age=1)
    assert not d.dispatch_ready(BINDING) and not d.confirmed_standstill(BINDING, 0)
    report(d)
    assert d.dispatch_ready(BINDING) and d.confirmed_standstill(BINDING, 0) == "A"


@pytest.mark.parametrize("payload", [
    b"{", b"[]", b'{"timestamp":"invalid"}', b'{"agvPosition":{"x":null,"y":1}}',
])
def test_corrupt_state_revokes_permit_and_standstill(payload):
    d = discovery()
    report(d)
    assert d.confirmed_standstill(BINDING, 0) == "A"
    change = Mock()
    d.on_admission_change = change
    d._on_message(None, None, SimpleNamespace(topic=KEY + "/state", retain=False, payload=payload))
    assert not d.dispatch_permits(0) and not d.confirmed_standstill(BINDING, 0)
    change.assert_called_once()


@pytest.mark.parametrize("problem", [
    {"paused": True}, {"errors": [{"errorLevel": "FATAL"}]}, {"errors": [{}]},
    {"errors": "invalid"}, {"operatingMode": "MANUAL"}, {"serialNumber": "other"},
    {"version": "1.1.0"},
    {"safetyState": {"eStop": "MANUAL", "fieldViolation": False}},
    {"safetyState": {"eStop": "NONE", "fieldViolation": True}},
    {"safetyState": None}, {"safetyState": {}},
    {"agvPosition": {"positionInitialized": False, "x": 0, "y": 0}},
    {"agvPosition": {"positionInitialized": True, "x": float("nan"), "y": 0}},
    {"agvPosition": {"positionInitialized": True, "x": 10**500, "y": 0, "theta": 0}},
])
def test_older_report_cannot_undo_revocation(problem):
    d = discovery()
    report(d, age=3)
    assert d.dispatch_ready(BINDING)
    report(d, age=1, **problem)
    assert not d.dispatch_ready(BINDING)
    report(d, age=2)
    assert not d.dispatch_ready(BINDING)
    report(d)
    assert d.dispatch_ready(BINDING)


def test_disconnect_and_reconnect_require_new_vehicle_report():
    d = discovery()
    report(d)
    d._on_disconnect(None, None, None, 0)
    d.connected = True
    assert not d.dispatch_ready(BINDING) and not d.confirmed_standstill(BINDING, 0)
    report(d, age=1)
    assert not d.dispatch_ready(BINDING)
    report(d)
    assert d.dispatch_ready(BINDING)
    d.record("uagv", "v2", "acme", "1", "connection", {"connectionState": "OFFLINE"})
    report(d)
    assert not d.dispatch_ready(BINDING)


@pytest.mark.parametrize("extra", [
    {"vda5050:manufacturer": ""}, {"vda5050:serialNumber": "1/2"},
    {"vda5050:version": "3.0"}, {"vda5050:interfaceName": "+"},
])
def test_invalid_registration_cannot_fall_back_to_loopback(extra):
    props = {"vda5050:manufacturer": "acme", "vda5050:serialNumber": "1"}
    assert _vda_key({"properties": props}) == KEY
    with pytest.raises(VehicleStateError):
        _vda_key({"properties": {**props, **extra}})


@pytest.mark.parametrize("body", [
    {}, {**READY, "ready": False}, {**READY, "ready": "yes"}, {**READY, "protocol": True},
    {**READY, "protocol": 1}, {**READY, "startedUs": 0}, {**READY, "instance": ""},
    {**READY, "issuedUs": 0},
])
async def test_incompatible_or_expired_guard_denies_new_orders(body):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(GuardUnavailable):
            await check_admission(client, BASE, "test-key")


async def test_snapshot_bound_to_kernel_key_and_operating_session():
    requests = []
    instance = "first"
    permit = {"sampledUs": 2200000, "expiresMs": 7000, "node": "A", "mapId": None}
    snapshots = []

    def handle(req):
        assert str(req.url) == f"http://kernel:{get_settings().rcs_admission_port}/v1/admission"
        assert req.headers["X-Api-Access-Key"] == "test-key"
        requests.append(req.method)
        status = {**READY, "instance": instance, "startedUs": 1 if instance == "first" else 3200000}
        if req.method == "PUT":
            data = json.loads(req.content)
            if data["instance"] != instance:
                return httpx.Response(409)
            snapshots.append(data["permits"])
            assert data["protocol"] == 2
            status["issuedUs"] = data["issuedUs"]
        return httpx.Response(200, json=status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        sender = PermitPublisher(client, BASE, "test-key")
        await sender.publish(3000000, {KEY: permit})
        instance = "second"
        with pytest.raises(GuardUnavailable):
            await sender.publish(3500000, {KEY: permit})
        await sender.publish(4000000, {KEY: permit})
        fresh = {**permit, "sampledUs": 4400000}
        await sender.publish(4500000, {KEY: fresh})
    assert snapshots == [{KEY: permit}, {}, {KEY: fresh}]
    assert requests == ["GET", "PUT", "PUT", "GET", "PUT", "PUT"]


async def test_preflight_waits_for_revocation_even_during_request(monkeypatch):
    d = discovery()
    monkeypatch.setattr(admission, "get_discovery", lambda: d)
    report(d)
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        if calls == 1:
            report(d, paused=True)
            return d.admission_changed_us - 1
        return d.admission_changed_us

    await admission.ensure_current_admission(SimpleNamespace(ensure_dispatch_guard=check))
    assert calls == 2


async def test_publisher_recovers_and_wakes_on_telemetry(monkeypatch):
    d = discovery()
    stop = asyncio.Event()
    sent = asyncio.Queue()
    trigger = AsyncMock()
    fail = True

    async def publish(_self, issued_us, permits):
        nonlocal fail
        assert issued_us <= time.time_ns() // 1000
        sent.put_nowait(permits)
        if fail:
            fail = False
            raise GuardUnavailable("offline")
        return 1

    monkeypatch.setattr(PermitPublisher, "publish", publish)
    monkeypatch.setattr(admission, "_redispatch", trigger)
    task = asyncio.create_task(admission.run_admission(d, stop))
    try:
        async with asyncio.timeout(4):
            assert await sent.get() == {}
            assert await sent.get() == {}
            await asyncio.sleep(0)
            trigger.assert_awaited_once()
            report(d)
            assert KEY in await sent.get()
            await asyncio.sleep(0)
            assert trigger.await_count == 2
            d._on_disconnect(None, None, None, 0)
            assert await sent.get() == {}
            assert trigger.await_count == 2
    finally:
        stop.set()
        await task
    assert d.on_admission_change is None


async def test_map_change_during_redispatch_still_wakes_waiting_orders(monkeypatch):
    d = discovery()
    stop = asyncio.Event()
    first_started = asyncio.Event()
    release = asyncio.Event()
    retriggered = asyncio.Event()
    sent = asyncio.Queue()

    async def trigger():
        if not first_started.is_set():
            first_started.set()
            await release.wait()
        else:
            retriggered.set()

    async def publish(_self, issued_us, permits):
        sent.put_nowait(permits[KEY]["mapId"])
        return 1

    monkeypatch.setattr(admission, "_redispatch", trigger)
    monkeypatch.setattr(PermitPublisher, "publish", publish)
    pose = {"positionInitialized": True, "x": 0, "y": 0, "theta": 0}
    report(d, agvPosition={**pose, "mapId": "wrong"})
    task = asyncio.create_task(admission.run_admission(d, stop))
    try:
        async with asyncio.timeout(3):
            await first_started.wait()
            assert await sent.get() == "wrong"
            report(d, agvPosition={**pose, "mapId": "hall"})
            assert await sent.get() == "hall"
            release.set()
            await retriggered.wait()
    finally:
        stop.set()
        await task
