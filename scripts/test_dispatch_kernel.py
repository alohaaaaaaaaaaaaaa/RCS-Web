"""Run via scripts/test_dispatch_kernel.sh against its isolated openTCS 7.5.0 container."""

import asyncio
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import stress_model
from app.adapters.kernel_client.admission import GuardUnavailable, PermitPublisher
from app.adapters.kernel_client.http import HttpKernelGateway, KernelApiError
from app.adapters.kernel_client.pool import close_client
from app.application.fleet.admission import ensure_current_admission, run_admission
from app.application.fleet.discovery import VdaDiscovery, set_discovery
from app.application.orders.preflight import PreflightError, validate_dispatch
from app.application.plant_model.precheck import compile_model
from app.core.config import get_settings

STARTS = {"V1": "P-0-0", "V2": "P-2-0"}


def model(paused: bool, registered: bool) -> dict[str, Any]:
    stress_model.ROWS, stress_model.COLS, stress_model.SPACING = 3, 7, 1000
    stress_model.VEHICLES, stress_model.LOCATIONS = 2, 1
    raw = stress_model.build()
    for vehicle, (name, point) in zip(raw["vehicles"], STARTS.items(), strict=True):
        vehicle["name"] = name
        vehicle["properties"][0]["value"] = point
    if paused:
        # Make V2's starting point a siding. Otherwise an equally short route
        # for V1 can go through the paused vehicle and never reach P-2-1.
        raw["paths"] = [
            edge for edge in raw["paths"]
            if {edge["srcPointName"], edge["destPointName"]} != {"P-1-0", "P-2-0"}
        ]
        raw["vehicles"][1]["properties"].append({"key": "vda5050:paused", "value": "true"})
    if registered:
        # Keep the loopback driver for motion. Supply VDA eligibility independently.
        raw["vehicles"][1]["properties"].extend([
            {"key": "vda5050:manufacturer", "value": "test"},
            {"key": "vda5050:serialNumber", "value": "2"},
            {"key": "vda5050:mapId", "value": "hall"},
        ])
        start = next(point for point in raw["points"] if point["name"] == STARTS["V2"])
        start["properties"] = [{"key": "vda5050:mapId", "value": "dock"}]
    return compile_model(raw)


async def install(
    kernel: HttpKernelGateway, *, paused: bool = False, registered: bool = False,
    dead_end: str | None = None,
) -> None:
    plant = model(paused, registered)
    if dead_end:
        plant["paths"] = [p for p in plant["paths"] if p["srcPointName"] != dead_end]
        for path in plant["paths"]:
            path["maxReverseVelocity"] = 0
    await kernel.put_plant_model(plant)
    for name in STARTS:
        await kernel.set_integration_level(name, "TO_BE_UTILIZED")
    async with asyncio.timeout(30):
        while True:
            fleet = {v["name"]: v for v in await kernel.list_vehicles()}
            if fleet.keys() == STARTS.keys() and all(
                v["state"] == v["procState"] == "IDLE"
                and v["paused"] is False
                and v["currentPosition"] == STARTS[name]
                and v["integrationLevel"] == "TO_BE_UTILIZED"
                for name, v in fleet.items()
            ):
                assert (fleet["V2"]["properties"].get("vda5050:paused") == "true") == paused
                return
            await asyncio.sleep(0.1)


@asynccontextmanager
async def heartbeat(publisher: PermitPublisher) -> AsyncIterator[None]:
    # The loopback vehicles need a live site snapshot but no VDA identity.
    async def refresh() -> None:
        while True:
            await asyncio.sleep(0.5)
            await publisher.publish(time.time_ns() // 1000, {})

    await publisher.publish(time.time_ns() // 1000, {})
    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(refresh())
        try:
            yield
        finally:
            task.cancel()


async def send(
    kernel: HttpKernelGateway,
    name: str,
    point: str,
    intended: str | None = None,
    *,
    guard_closed: bool = False,
) -> None:
    stops = [{"locationName": point, "operation": "MOVE"}]
    try:
        await validate_dispatch(kernel, stops, intended)
    except PreflightError as error:
        if not guard_closed or error.code != "DISPATCH_GUARD_UNAVAILABLE":
            raise
        # Simulate an already accepted order reaching the kernel after a heartbeat loss.
    else:
        assert not guard_closed, name
    payload: dict[str, Any] = {"incompleteName": False, "destinations": stops}
    if intended:
        payload["intendedVehicle"] = intended
    await kernel.create_transport_order(name, payload)
    await kernel.trigger_dispatcher()


async def expect_order(
    kernel: HttpKernelGateway,
    name: str,
    state: str,
    vehicle: str | None = None,
    *,
    intended: str | None = None,
) -> None:
    deadline = time.monotonic() + 20
    while True:
        order = await kernel.get_transport_order(name)
        actual = (order["state"], order.get("processingVehicle"), order.get("intendedVehicle"))
        if actual == (state, vehicle, intended):
            return
        if (
            actual[2] != intended
            or actual[1] not in (None, vehicle)
            or actual[0] in {"FAILED", "UNROUTABLE", "WITHDRAWN", "FINISHED"}
            or time.monotonic() > deadline
        ):
            raise AssertionError(f"{name}: expected {(state, vehicle, intended)}, got {actual}")
        await asyncio.sleep(0.1)


async def check_closed(kernel: HttpKernelGateway, name: str, point: str) -> None:
    async with asyncio.timeout(6):
        while True:
            try:
                await kernel.ensure_dispatch_guard()
            except GuardUnavailable:
                break
            await asyncio.sleep(0.1)
    await send(kernel, name, point, guard_closed=True)
    # A single DISPATCHABLE snapshot can race with the asynchronous dispatcher.
    for _ in range(3):
        await kernel.trigger_dispatcher()
        await asyncio.sleep(0.2)
        await expect_order(kernel, name, "DISPATCHABLE")
    print(f"PASS {name}: rejected by preflight and held by kernel")


async def scenarios(kernel: HttpKernelGateway, publisher: PermitPublisher) -> None:
    await install(kernel)
    await check_closed(kernel, "MissingHeartbeat", "P-0-1")
    async with heartbeat(publisher):
        await kernel.trigger_dispatcher()
        await expect_order(kernel, "MissingHeartbeat", "FINISHED", "V1")
        await send(kernel, "Nearest", "P-2-1")
        await expect_order(kernel, "Nearest", "FINISHED", "V2")
        print("PASS unpinned orders go to the nearer vehicle on either side")

        # V2 is free when the second job for V1 is placed. It must not take that job.
        await send(kernel, "Long", "P-0-6", "V1")
        await expect_order(kernel, "Long", "BEING_PROCESSED", "V1", intended="V1")
        await send(kernel, "Pinned", "P-0-5", "V1")
        await expect_order(kernel, "Pinned", "DISPATCHABLE", intended="V1")
        await send(kernel, "Short", "P-2-3", "V2")
        await expect_order(kernel, "Short", "BEING_PROCESSED", "V2", intended="V2")
        await send(kernel, "Queued", "P-2-4")
        await expect_order(kernel, "Queued", "DISPATCHABLE")
        await expect_order(kernel, "Queued", "BEING_PROCESSED", "V2")
        await expect_order(kernel, "Short", "FINISHED", "V2", intended="V2")
        await expect_order(kernel, "Long", "BEING_PROCESSED", "V1", intended="V1")
        await expect_order(kernel, "Pinned", "DISPATCHABLE", intended="V1")
        await expect_order(kernel, "Queued", "FINISHED", "V2")
        await expect_order(kernel, "Pinned", "FINISHED", "V1", intended="V1")
        print("PASS first free V2 took the queued order and busy V1 kept its explicit order")

    await check_closed(kernel, "ExpiredHeartbeat", "P-2-5")
    async with heartbeat(publisher):
        await kernel.trigger_dispatcher()
        await expect_order(kernel, "ExpiredHeartbeat", "FINISHED", "V2")
        print("PASS fresh heartbeat resumed dispatch of the same order")

    await install(kernel, paused=True)
    # The old operating session cannot authorize the newly loaded fleet.
    try:
        await publisher.publish(time.time_ns() // 1000, {})
    except GuardUnavailable as error:
        cause = error.__cause__
        assert isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code == 409
    else:
        raise AssertionError("New model accepted a permit for the old session")
    print("PASS previous session rejected after model replacement")
    async with heartbeat(publisher):
        await send(kernel, "Paused", "P-2-1")
        await expect_order(kernel, "Paused", "BEING_PROCESSED", "V1")
        await expect_order(kernel, "Paused", "FINISHED", "V1")
        print("PASS nearer idle V2 blocked by vda5050:paused=true")


def report(discovery: VdaDiscovery, node: str = "P-2-0", *, estop: str = "NONE",
           map_id: str | None = None, omit_errors: bool = False) -> None:
    state: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(), "lastNodeId": node,
        "manufacturer": "test", "serialNumber": "2", "errors": [],
        "paused": False, "driving": False, "operatingMode": "AUTOMATIC",
        "safetyState": {"eStop": estop, "fieldViolation": False},
    }
    if map_id is not None:
        state["agvPosition"] = {
            "mapId": map_id, "positionInitialized": True, "x": 0, "y": 2, "theta": 0,
        }
    if omit_errors:
        del state["errors"]
    discovery.record("uagv", "v2", "test", "2", "state", state)


@asynccontextmanager
async def fresh_session(kernel: HttpKernelGateway) -> AsyncIterator[VdaDiscovery]:
    discovery = VdaDiscovery("localhost", 1883)
    discovery.connected = True
    set_discovery(discovery)
    report(discovery, map_id="dock")
    await install(kernel, registered=True)
    stop = asyncio.Event()
    worker = asyncio.create_task(run_admission(discovery, stop))
    try:
        async with asyncio.timeout(6):
            while True:
                try:
                    await ensure_current_admission(kernel)
                    break
                except GuardUnavailable:
                    await asyncio.sleep(0.1)
        yield discovery
    finally:
        stop.set()
        await worker
        set_discovery(None)
        await close_client()


async def model_switch(kernel: HttpKernelGateway) -> None:
    """Check Python preflight and a pending order already in the real kernel."""
    async with fresh_session(kernel) as discovery:
        stops = [{"locationName": "P-2-1", "operation": "MOVE"}]
        await kernel.create_transport_order("MapSwitch", {
            "incompleteName": False, "intendedVehicle": "V2", "destinations": stops,
        })
        for reason in ("previous session", "wrong point map", "missing errors"):
            if reason == "wrong point map":
                report(discovery, map_id="hall")
            elif reason == "missing errors":
                report(discovery, map_id="dock", omit_errors=True)
            await ensure_current_admission(kernel)
            try:
                await validate_dispatch(kernel, stops, "V2")
            except PreflightError as error:
                assert error.code == "VEHICLE_OFFLINE", error
            else:
                raise AssertionError(f"Preflight admitted {reason}")
            await kernel.trigger_dispatcher()
            await asyncio.sleep(0.25)
            await expect_order(kernel, "MapSwitch", "DISPATCHABLE", intended="V2")
        report(discovery, map_id="dock")
        await expect_order(kernel, "MapSwitch", "FINISHED", "V2", intended="V2")
        print("PASS only a new complete state on the point's effective map admits V2")


async def revoke_while_queued(kernel: HttpKernelGateway) -> None:
    """A named order waiting on a busy vehicle must be rechecked at assignment."""
    async with fresh_session(kernel) as discovery:
        report(discovery)
        await send(kernel, "Current", "P-2-3", "V2")
        await expect_order(kernel, "Current", "BEING_PROCESSED", "V2", intended="V2")
        await send(kernel, "Held", "P-2-4", "V2")
        await expect_order(kernel, "Held", "DISPATCHABLE", intended="V2")
        report(discovery, estop="MANUAL")
        await ensure_current_admission(kernel)
        # The real vehicle handles its own stop. Let loopback finish the current
        # movement to exercise the next assignment with an idle kernel vehicle.
        await expect_order(kernel, "Current", "FINISHED", "V2", intended="V2")
        for _ in range(3):
            await kernel.trigger_dispatcher()
            await asyncio.sleep(0.2)
            await expect_order(kernel, "Held", "DISPATCHABLE", intended="V2")
        report(discovery, "P-2-3")
        # No manual trigger on recovery. The publisher wakes the dispatcher.
        await expect_order(kernel, "Held", "FINISHED", "V2", intended="V2")
        print("PASS VDA revocation held a queued named order until telemetry recovered")


async def check_one_way(kernel: HttpKernelGateway, publisher: PermitPublisher) -> None:
    first, last = "P-0-1", "P-1-0"
    await install(kernel, dead_end=first)
    async with heartbeat(publisher):
        for point in (first, last):
            await validate_dispatch(kernel, [{"locationName": point, "operation": "MOVE"}], "V1")
        stops = [{"locationName": point, "operation": "MOVE"} for point in (first, last)]
        try:
            await validate_dispatch(kernel, stops, "V1")
        except PreflightError as error:
            assert error.code == "ROUTE_UNREACHABLE", error
        else:
            raise AssertionError("The second hop leaves a one-way dead end")
        await validate_dispatch(kernel, list(reversed(stops)), "V1")
        print("PASS preflight rejects a one-way dead end and accepts the reverse stop sequence")


async def main() -> None:
    base = f"http://127.0.0.1:{int(sys.argv[1])}/v1"
    key = sys.stdin.readline().strip()
    if not key:
        raise RuntimeError("Use scripts/test_dispatch_kernel.sh")
    get_settings().kernel_base_url = base
    get_settings().kernel_api_key = key
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        kernel = HttpKernelGateway(base, key, client)
        async with asyncio.timeout(60):
            while True:
                try:
                    version = await kernel.kernel_version()
                    break
                except (httpx.TransportError, KernelApiError):
                    await asyncio.sleep(0.3)
        assert version["baselineVersion"] == "7.5.0", version
        await scenarios(kernel, PermitPublisher(client, base, key))
        await model_switch(kernel)
        await revoke_while_queued(kernel)
        await check_one_way(kernel, PermitPublisher(client, base, key))


if __name__ == "__main__":
    asyncio.run(main())
