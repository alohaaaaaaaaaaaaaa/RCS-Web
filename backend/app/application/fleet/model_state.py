"""Vehicle safeguards shared by whole-plant-model writes."""

from __future__ import annotations

import asyncio
import copy
from typing import Any, TypedDict

from app.adapters.kernel_client.base import KernelGateway

IN_FLIGHT_ORDER_STATES = ("RAW", "ACTIVE", "DISPATCHABLE", "BEING_PROCESSED")
PAUSE_TIMEOUT_S = 2.0
PAUSE_POLL_S = 0.1


class VehicleState(TypedDict):
    paused: bool
    level: str | None


class VehicleStateError(RuntimeError):
    pass


def model_for_put(model: dict[str, Any]) -> dict[str, Any]:
    """GET 回来的模型直接 PUT 回去：去掉内核会自己计算、不接受写入的空字段"""
    out = copy.deepcopy(model)
    for v in out.get("vehicles") or []:
        for key in [k for k, val in v.items() if val is None]:
            v.pop(key)
    return out


async def capture_states(
    gateway: KernelGateway, *, names: set[str] | None = None, require_levels: bool = True
) -> dict[str, VehicleState]:
    """Never infer "not paused" or an integration level from an incomplete DTO."""
    states: dict[str, VehicleState] = {}
    for v in await gateway.list_vehicles():
        name = v.get("name")
        if not name or name in states:
            raise VehicleStateError(f"车辆名称缺失或重复：{name!r}")
        if names is not None and name not in names:
            continue
        paused = v.get("paused")
        if not isinstance(paused, bool):
            raise VehicleStateError(f"车辆 {name} 暂停状态未知")
        level = v.get("integrationLevel")
        if not isinstance(level, str) or not level.strip():
            if require_levels:
                raise VehicleStateError(f"车辆 {name} 集成等级未知")
            level = None
        states[name] = {"paused": paused, "level": level}
    return states


async def _verify_states(
    gateway: KernelGateway,
    pauses: dict[str, bool],
    *,
    exact_fleet: bool = False,
    levels: dict[str, str] | None = None,
) -> None:
    """Check all retained vehicles in the same read, including unchanged ones."""
    deadline = asyncio.get_running_loop().time() + PAUSE_TIMEOUT_S
    while True:
        try:
            current = {v["name"]: v for v in await gateway.list_vehicles()}
        except Exception as exc:
            if asyncio.get_running_loop().time() >= deadline:
                raise VehicleStateError(f"车辆状态回读失败：{exc}") from exc
        else:
            failed = {
                name
                for name, value in pauses.items()
                if current.get(name, {}).get("paused") is not value
            }
            if exact_fleet:
                failed.update(current.keys() - pauses.keys())
            wrong_levels = {
                name
                for name, value in (levels or {}).items()
                if current.get(name, {}).get("integrationLevel") != value
            }
            if not failed and not wrong_levels:
                return
            if asyncio.get_running_loop().time() >= deadline:
                details = []
                if failed:
                    details.append(f"车辆暂停状态核对失败：{sorted(failed)}")
                if wrong_levels:
                    details.append(f"车辆集成等级核对失败：{sorted(wrong_levels)}")
                raise VehicleStateError("；".join(details))
        await asyncio.sleep(PAUSE_POLL_S)


async def pause_and_verify(gateway: KernelGateway, states: dict[str, VehicleState]) -> None:
    """A successful pause request alone does not guarantee the vehicle is paused."""
    for name, state in states.items():
        if not state["paused"]:
            try:
                await gateway.pause_vehicle(name)
            except Exception as exc:
                raise VehicleStateError(f"暂停车辆 {name} 失败：{exc}") from exc
    await _verify_states(gateway, dict.fromkeys(states, True), exact_fleet=True)


async def restore_states(
    gateway: KernelGateway,
    states: dict[str, VehicleState],
    *,
    removed: set[str] | None = None,
    restore_levels: bool = True,
) -> None:
    """Restore pauses before re-enabling dispatch, also after a partial pause failure."""
    wanted = {name: state for name, state in states.items() if not removed or name not in removed}
    if not wanted:
        return
    pauses = {name: state["paused"] for name, state in wanted.items()}
    # Older snapshots can have no saved level. Do not guess one.
    levels = {
        name: level
        for name, state in wanted.items()
        if restore_levels and (level := state["level"])
    }
    current = await capture_states(gateway, names=set(wanted), require_levels=bool(levels))
    errors: list[str] = []
    for name, paused in pauses.items():
        if name not in current:
            errors.append(f"{name} 不存在")
            continue
        try:
            if paused != current[name]["paused"]:
                if paused:
                    await gateway.pause_vehicle(name)
                else:
                    await gateway.resume_vehicle(name)
        except Exception as exc:
            errors.append(f"{name}：{exc}")
    if errors:
        raise VehicleStateError("恢复车辆暂停状态失败：" + "；".join(errors))

    # Confirm operator pauses before enabling dispatch. A level change can also
    # reset paused, so the last read must verify both values for every vehicle.
    await _verify_states(gateway, pauses)
    if not levels:
        return
    for name, level in levels.items():
        if level != current[name]["level"]:
            try:
                await gateway.set_integration_level(name, level)
            except Exception as exc:
                errors.append(f"{name}：{exc}")
    if errors:
        raise VehicleStateError("恢复车辆集成等级失败：" + "；".join(errors))
    await _verify_states(gateway, pauses, levels=levels)
