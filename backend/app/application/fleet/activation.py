"""Readback and dispatch safeguards for new and manually enabled vehicles."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.adapters.kernel_client.base import KernelGateway
from app.application.fleet.discovery import get_discovery
from app.application.fleet.model_state import VehicleStateError, _vda_key

ADOPTION_WAIT_S = 4.0
LEVEL_WAIT_S = 2.0
POLL_S = 0.2


def _validate(
    name: str,
    model: dict[str, Any],
    vehicles: list[dict[str, Any]],
    *,
    expected_key: str | None,
    since: float,
    dispatch: bool,
) -> dict[str, Any]:
    vehicle = next((v for v in vehicles if v.get("name") == name), None)
    if not vehicle:
        raise VehicleStateError(f"内核尚未识别车辆 {name}")
    definition: dict[str, Any] = next(
        (v for v in model.get("vehicles") or [] if v.get("name") == name), {}
    )
    key = _vda_key(definition) or _vda_key(vehicle)
    if expected_key and key != expected_key:
        raise VehicleStateError(f"车辆 {name} 的内核登记与车端标识不一致")
    if not key:
        # Loopback vehicles get an initial position only after being enabled.
        return vehicle
    if _vda_key(vehicle) not in (None, key):
        raise VehicleStateError(f"车辆 {name} 运行时标识与登记不一致")
    node = vehicle.get("currentPosition")
    if not node:
        raise VehicleStateError(f"内核尚未采纳车辆 {name} 的位置，请核对点位后重同步")
    if node not in {p.get("name") for p in model.get("points") or []}:
        raise VehicleStateError(f"车辆 {name} 的点位 {node} 不在当前地图中")
    for other in vehicles:
        if other.get("name") != name and other.get("currentPosition") == node:
            raise VehicleStateError(f"点位 {node} 已被车辆 {other.get('name')} 占用")
    discovery = get_discovery()
    if not discovery or discovery.confirmed_standstill(key, since) != node:
        raise VehicleStateError(f"车辆 {name} 缺少与内核点位一致的最新停稳回报")
    if dispatch:
        props = vehicle.get("properties") or {}
        if (
            vehicle.get("paused") is not False
            or (isinstance(props, dict) and str(props.get("vda5050:paused")).lower() == "true")
            or not discovery.dispatch_ready(key)
        ):
            raise VehicleStateError(f"车辆 {name} 已暂停、离线或存在故障，请确认车端状态")
        if (
            vehicle.get("state") != "IDLE"
            or vehicle.get("transportOrder")
            or vehicle.get("driving")
        ):
            raise VehicleStateError(f"车辆 {name} 未空闲，不能启用调度或试走")
    return vehicle


async def check_activation(
    gateway: KernelGateway,
    name: str,
    *,
    expected_key: str | None = None,
    dispatch: bool = True,
    wait_for_adoption: bool = False,
) -> dict[str, Any]:
    """Inside the site lock, wait for fresh telemetry after model replacement."""
    since = time.monotonic() if wait_for_adoption else 0.0
    deadline = since + ADOPTION_WAIT_S
    model = await gateway.get_plant_model()
    while True:
        try:
            return _validate(
                name,
                model,
                await gateway.list_vehicles(),
                expected_key=expected_key,
                since=since,
                dispatch=dispatch,
            )
        except VehicleStateError:
            if not wait_for_adoption or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(POLL_S)


async def _set_and_verify(gateway: KernelGateway, name: str, level: str) -> None:
    try:
        await gateway.set_integration_level(name, level)
    except Exception as exc:
        # A lost response does not tell us whether openTCS applied the change.
        if (await gateway.get_vehicle(name)).get("integrationLevel") == level:
            return
        raise VehicleStateError(f"内核未确认车辆 {name} 的调度等级") from exc
    deadline = time.monotonic() + LEVEL_WAIT_S
    while (await gateway.get_vehicle(name)).get("integrationLevel") != level:
        if time.monotonic() >= deadline:
            raise VehicleStateError(f"车辆 {name} 调度等级回读超时")
        await asyncio.sleep(POLL_S)


async def set_checked_level(gateway: KernelGateway, name: str, level: str) -> None:
    """Do not leave an unresolved enablement request unattended."""
    if level != "TO_BE_UTILIZED":
        await _set_and_verify(gateway, name, level)
        return
    await check_activation(gateway, name)
    try:
        await _set_and_verify(gateway, name, level)
    except Exception as exc:
        try:
            await _set_and_verify(gateway, name, "TO_BE_RESPECTED")
        except Exception as hold:
            raise VehicleStateError(f"车辆 {name} 调度状态不明，请立即人工核对现场") from hold
        raise VehicleStateError(f"车辆 {name} 启用未获确认，已恢复为只占位") from exc
