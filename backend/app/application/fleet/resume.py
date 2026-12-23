"""Operator-requested VDA stopPause. Resuming a device never enables dispatch."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.adapters.kernel_client.base import KernelGateway
from app.application.fleet.activation import set_checked_level
from app.application.fleet.discovery import VdaBinding, get_discovery
from app.application.fleet.model_state import (
    TERMINAL_ORDER_STATES,
    VdaRegistry,
    VehicleStateError,
    adapter_paused,
    model_properties,
    vda_key,
)

RESUME_TIMEOUT_S = 5.0
POLL_S = 0.15
STANDBY = "TO_BE_RESPECTED"
logger = logging.getLogger("rcsweb.fleet")


async def _check_orders(gateway: KernelGateway, name: str) -> None:
    for order in await gateway.list_transport_orders():
        if (
            order.get("state") not in TERMINAL_ORDER_STATES
            and name in (order.get("processingVehicle"), order.get("intendedVehicle"))
        ):
            raise VehicleStateError(f"车辆 {name} 仍有关联的未完成订单，请先核对订单")


async def resume_device(
    gateway: KernelGateway, name: str, *, topic_prefix: str, current_position: str
) -> str:
    """Caller holds the site's exclusive lock across isolation, command and readback."""
    requested = time.monotonic()
    model = await gateway.get_plant_model()
    registry = VdaRegistry(model)
    definitions = [v for v in model.get("vehicles") or [] if v.get("name") == name]
    if len(definitions) != 1 or vda_key(definitions[0]) != topic_prefix:
        raise VehicleStateError(f"车辆 {name} 的登记已变化，请刷新车辆列表")
    if not any(p.get("name") == current_position for p in model.get("points") or []):
        raise VehicleStateError(f"点位 {current_position} 不在当前地图中，请核对现场")

    async def read_vehicle() -> tuple[dict[str, Any], VdaBinding]:
        fleet = await gateway.list_vehicles()
        matches = [v for v in fleet if v.get("name") == name]
        if len(matches) != 1 or vda_key(matches[0]) != topic_prefix:
            raise VehicleStateError(f"车辆 {name} 的车端标识已变化，请刷新车辆列表")
        vehicle = matches[0]
        binding = registry.binding(vehicle)
        if not binding or binding.node != current_position:
            raise VehicleStateError(f"车辆 {name} 的当前位置已变化，请核对现场")
        if any(v is not vehicle and v.get("currentPosition") == current_position for v in fleet):
            raise VehicleStateError(f"点位 {current_position} 同时被其他车辆占用")
        if (
            vehicle.get("state") != "IDLE" or vehicle.get("procState") != "IDLE"
            or vehicle.get("transportOrder") or vehicle.get("driving")
            or not isinstance(vehicle.get("paused"), bool)
        ):
            raise VehicleStateError(f"车辆 {name} 未确认空闲停稳，请核对车辆及订单")
        if any(
            value for key, value in model_properties(vehicle).items()
            if key.startswith("vda5050:errors.")
        ):
            raise VehicleStateError(f"车辆 {name} 仍有告警，请先核对现场")
        return vehicle, binding

    vehicle, binding = await read_vehicle()
    level = vehicle.get("integrationLevel")
    if level not in (STANDBY, "TO_BE_UTILIZED"):
        raise VehicleStateError(f"车辆 {name} 的调度等级不支持恢复")
    initial_flag = adapter_paused(vehicle)
    if initial_flag is False:
        raise VehicleStateError(f"车辆 {name} 车端未暂停，请刷新车辆列表")
    initial_pause = vehicle["paused"]
    # A cached pause can predate a route or action. Wait for a complete sample
    # generated after the operator's request, including on second-precision AGVs.
    deadline = time.monotonic() + RESUME_TIMEOUT_S
    while True:
        discovery = get_discovery()
        if not discovery or not discovery.connected:
            raise VehicleStateError("车端通信不可用，未发送恢复指令")
        if discovery.resume_ready(binding, since=requested) == current_position:
            break
        if time.monotonic() >= deadline:
            raise VehicleStateError(f"车辆 {name} 未确认安全停稳且已暂停，请核对车端状态和任务")
        await asyncio.sleep(POLL_S)

    async def verify_paused(expected_level: str) -> bool:
        await _check_orders(gateway, name)
        vehicle, binding = await read_vehicle()
        if vehicle.get("integrationLevel") != expected_level or vehicle["paused"] != initial_pause:
            raise VehicleStateError(f"车辆 {name} 的调度等级或暂停状态已变化，请核对现场")
        flag = adapter_paused(vehicle)
        discovery = get_discovery()
        if (
            flag is False or (initial_flag is True and flag is None)
            or not discovery or discovery.resume_ready(binding, since=requested) != current_position
        ):
            raise VehicleStateError(f"车辆 {name} 车端暂停或停稳状态已变化，请核对现场")
        return flag is True

    expect_flag = await verify_paused(level)
    if level == "TO_BE_UTILIZED":
        await set_checked_level(gateway, name, STANDBY)
        # Recheck the selection and stop evidence after the asynchronous level change.
        expect_flag = await verify_paused(STANDBY) or expect_flag

    # openTCS 7.5 forwards stopPause even when the kernel flag is already false.
    # An HTTP acknowledgement or a lost response cannot prove the physical result.
    sent = time.monotonic()
    try:
        await gateway.resume_vehicle(name)
    except Exception as exc:
        logger.warning("Resume response uncertain for %s: %s", name, type(exc).__name__)
    deadline = time.monotonic() + RESUME_TIMEOUT_S
    while True:
        vehicle, binding = await read_vehicle()
        if vehicle.get("integrationLevel") != STANDBY:
            raise VehicleStateError(f"车辆 {name} 的调度等级已改变，请立即核对现场")
        flag = adapter_paused(vehicle)
        discovery = get_discovery()
        if (
            vehicle["paused"] is False and (flag is False or (flag is None and not expect_flag))
            and discovery
            and discovery.resume_ready(binding, since=sent, paused=False) == current_position
        ):
            return STANDBY
        if time.monotonic() >= deadline:
            raise VehicleStateError(f"车辆 {name} 恢复未获确认，仍保持只占位，请核对现场")
        await asyncio.sleep(POLL_S)
