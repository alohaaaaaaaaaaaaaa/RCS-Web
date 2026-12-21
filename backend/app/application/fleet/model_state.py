"""Vehicle safeguards shared by whole-plant-model writes."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import Any, NotRequired, TypedDict

from app.adapters.kernel_client.base import KernelGateway
from app.application.fleet.discovery import get_discovery

TERMINAL_ORDER_STATES = ("FINISHED", "FAILED", "WITHDRAWN", "UNROUTABLE")
PAUSE_TIMEOUT_S = 2.0
PAUSE_POLL_S = 0.1
RESTORE_TIMEOUT_S = 5.0


class VehicleState(TypedDict):
    paused: bool
    level: str | None
    vda_key: NotRequired[str]
    node: NotRequired[str]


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
    gateway: KernelGateway,
    *,
    names: set[str] | None = None,
    require_levels: bool = True,
    model: dict[str, Any] | None = None,
) -> dict[str, VehicleState]:
    """Never infer "not paused" or an integration level from an incomplete DTO."""
    states: dict[str, VehicleState] = {}
    definitions = {v["name"]: v for v in (model or {}).get("vehicles") or []}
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
        key = _vda_key(v) or _vda_key(definitions.get(name, {}))
        if key:
            states[name]["vda_key"] = key
            if node := v.get("currentPosition"):
                states[name]["node"] = node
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


def _vda_key(vehicle: dict[str, Any]) -> str | None:
    props = vehicle.get("properties") or {}
    if not isinstance(props, dict):
        props = {p.get("name"): p.get("value") for p in props if isinstance(p, dict)}
    manufacturer = props.get("vda5050:manufacturer")
    serial = props.get("vda5050:serialNumber")
    if not manufacturer or not serial:
        return None
    interface = props.get("vda5050:interfaceName") or "uagv"
    major = "v2" if str(props.get("vda5050:version", "2.0")).startswith("2") else "v1"
    return f"{interface}/{major}/{manufacturer}/{serial}"


def _check_stopped(vehicle: dict[str, Any]) -> None:
    if (
        vehicle.get("state") != "IDLE"
        or vehicle.get("procState") not in (None, "IDLE")
        or vehicle.get("driving")
        or vehicle.get("transportOrder")
    ):
        raise VehicleStateError(f"车辆 {vehicle.get('name')} 未确认停稳或仍有挂单，禁止改模")


async def verify_paused_order_vehicle(
    gateway: KernelGateway, vehicle_name: str, order_name: str,
) -> None:
    """Only validate an operator-paused vehicle. The caller checks order finality."""
    since = time.monotonic()
    model = await gateway.get_plant_model()
    definition: dict[str, Any] = next(
        (v for v in model.get("vehicles") or [] if v.get("name") == vehicle_name), {}
    )
    deadline = time.monotonic() + PAUSE_TIMEOUT_S
    while True:
        vehicle = await gateway.get_vehicle(vehicle_name)
        if (
            vehicle.get("name") != vehicle_name
            or vehicle.get("transportOrder") != order_name
            or not order_name
        ):
            raise VehicleStateError(f"车辆 {vehicle_name} 的挂单已改变，禁止释放")
        if (
            vehicle.get("paused") is not True
            or vehicle.get("state") != "IDLE"
            or vehicle.get("driving")
        ):
            raise VehicleStateError(f"车辆 {vehicle_name} 未确认暂停停稳，禁止释放")
        key = _vda_key(vehicle) or _vda_key(definition)
        if not key:
            return
        discovery = get_discovery()
        reported = discovery.confirmed_pause(key, since) if discovery else None
        if reported:
            if reported != vehicle.get("currentPosition"):
                raise VehicleStateError(f"车辆 {vehicle_name} 车端位置与内核位置不一致")
            return
        if time.monotonic() >= deadline:
            raise VehicleStateError(f"未收到车辆 {vehicle_name} 车端停稳及暂停确认，禁止释放")
        await asyncio.sleep(PAUSE_POLL_S)


async def pause_and_verify(
    gateway: KernelGateway,
    states: dict[str, VehicleState],
    source_model: dict[str, Any],
    target_model: dict[str, Any],
) -> None:
    """Check kernel and VDA state independently before every whole-model write."""
    definitions = {v["name"]: v for v in source_model.get("vehicles") or []}
    if source_model and definitions.keys() != states.keys():
        raise VehicleStateError("暂停前车辆清单与内核模型不一致")
    retained = {v["name"] for v in target_model.get("vehicles") or []}
    points = {p["name"] for p in target_model.get("points") or []}
    for vehicle in await gateway.list_vehicles():
        _check_stopped(vehicle)

    since: dict[str, float] = {}
    for name, state in states.items():
        since[name] = time.monotonic()
        if not state["paused"]:
            try:
                await gateway.pause_vehicle(name)
            except Exception as exc:
                raise VehicleStateError(f"暂停车辆 {name} 失败：{exc}") from exc
    await _verify_states(gateway, dict.fromkeys(states, True), exact_fleet=True)

    deadline = time.monotonic() + PAUSE_TIMEOUT_S
    while True:
        vehicles = await gateway.list_vehicles()
        if len(vehicles) != len(states) or {v["name"] for v in vehicles} != states.keys():
            raise VehicleStateError("暂停后车辆清单发生变化")
        waiting = []
        occupied: dict[str, str] = {}
        for vehicle in vehicles:
            name = vehicle["name"]
            _check_stopped(vehicle)
            if vehicle.get("paused") is not True:
                raise VehicleStateError(f"车辆 {name} 暂停状态已改变")
            node = vehicle.get("currentPosition")
            key = _vda_key(vehicle) or _vda_key(definitions.get(name, {}))
            if key:
                discovery = get_discovery()
                reported = discovery.confirmed_pause(key, since[name]) if discovery else None
                if not reported:
                    waiting.append(name)
                    continue
                if node and reported != node:
                    raise VehicleStateError(f"车辆 {name} 车端位置与内核位置不一致")
                # Resync may legitimately have no kernel position. A fresh VDA
                # report on a free node can re-establish it without guessing.
                node = reported
            if name in retained and (not node or node not in points):
                raise VehicleStateError(f"车辆 {name} 的当前点位 {node} 在目标模型中无效")
            if node:
                if node in occupied:
                    raise VehicleStateError(f"车辆 {name} 与 {occupied[node]} 的点位 {node} 冲突")
                occupied[node] = name
        if not waiting:
            # A newly registered vehicle has no kernel record to pause yet.
            # Do not replace the model on stale, moving or conflicting evidence.
            for definition in target_model.get("vehicles") or []:
                name = definition["name"]
                key = _vda_key(definition)
                if name in states or not key:
                    continue
                discovery = get_discovery()
                node = discovery.confirmed_standstill(key, 0.0) if discovery else None
                if not node:
                    raise VehicleStateError(f"待接入车辆 {name} 缺少最新停稳及点位回报")
                if node not in points:
                    raise VehicleStateError(f"待接入车辆 {name} 点位 {node} 不在地图中")
                if node in occupied:
                    raise VehicleStateError(f"点位 {node} 已被车辆 {occupied[node]} 占用")
                occupied[node] = name
            return
        if time.monotonic() >= deadline:
            raise VehicleStateError(f"未收到车端停稳及暂停确认：{waiting}")
        await asyncio.sleep(PAUSE_POLL_S)


async def _wait_vda_restoration(
    gateway: KernelGateway,
    wanted: dict[str, VehicleState],
    keys: dict[str, str],
    *,
    sent: dict[str, float] | None = None,
) -> None:
    """Wait for adapter reattachment first, then for a fresh vehicle response."""
    if not keys:
        return
    deadline = time.monotonic() + RESTORE_TIMEOUT_S
    while True:
        vehicles = {v["name"]: v for v in await gateway.list_vehicles()}
        discovery = get_discovery()
        waiting = []
        occupied: set[str] = set()
        for name, key in keys.items():
            vehicle = vehicles.get(name, {})
            expected = wanted[name]
            node = vehicle.get("currentPosition")
            if vehicle.get("transportOrder") or vehicle.get("driving"):
                raise VehicleStateError(f"车辆 {name} 恢复时仍有挂单或运动")
            if (actual_key := _vda_key(vehicle)) and actual_key != key:
                raise VehicleStateError(f"车辆 {name} 恢复时车端标识已改变")
            if not node or vehicle.get("state") != "IDLE":
                waiting.append(name)
                continue
            if node in occupied or node != expected.get("node", node):
                raise VehicleStateError(f"车辆 {name} 恢复时点位冲突或已改变：{node}")
            occupied.add(node)
            if sent is None:
                continue
            paused = expected["paused"]
            reported = (
                discovery.confirmed_standstill(key, sent[name], paused=paused)
                if discovery else None
            )
            props = vehicle.get("properties") or {}
            flag = props.get("vda5050:paused") if isinstance(props, dict) else None
            if (
                vehicle.get("paused") is not paused or reported != node
                or (flag is not None and str(flag).lower() != str(paused).lower())
            ):
                waiting.append(name)
        if not waiting:
            return
        if time.monotonic() >= deadline:
            raise VehicleStateError(f"车端暂停状态或位置恢复未确认：{waiting}")
        await asyncio.sleep(PAUSE_POLL_S)


async def _hold_for_recovery(gateway: KernelGateway, keys: dict[str, str]) -> None:
    """A lost acknowledgement must leave dispatch disabled, including on fleet edits."""
    errors = []
    for name in keys:
        try:
            await gateway.pause_vehicle(name)
        except Exception as exc:
            errors.append(f"暂停 {name}：{exc}")
        try:
            vehicle = await gateway.get_vehicle(name)
            if vehicle.get("integrationLevel") == "TO_BE_UTILIZED":
                await gateway.set_integration_level(name, "TO_BE_RESPECTED")
        except Exception as exc:
            errors.append(f"停止调度 {name}：{exc}")
    if errors:
        raise VehicleStateError("安全暂停失败，需人工检查：" + "；".join(errors))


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
    keys: dict[str, str] = {}
    if restore_levels:
        for name, state in wanted.items():
            key = state.get("vda_key")
            if not key and name in current:
                key = current[name].get("vda_key")
            if key:
                keys[name] = key
    try:
        await _restore(gateway, wanted, keys, current, pauses, levels)
    except Exception as exc:
        try:
            await _hold_for_recovery(gateway, keys)
        except VehicleStateError as hold_error:
            raise VehicleStateError(f"{exc}；{hold_error}") from exc
        raise


async def _restore(
    gateway: KernelGateway,
    wanted: dict[str, VehicleState],
    keys: dict[str, str],
    current: dict[str, VehicleState],
    pauses: dict[str, bool],
    levels: dict[str, str],
) -> None:
    errors: list[str] = []
    await _wait_vda_restoration(gateway, wanted, keys)
    sent: dict[str, float] = {}
    for name, paused in pauses.items():
        if name not in current:
            errors.append(f"{name} 不存在")
            continue
        try:
            # A model PUT resets kernel.paused to false even if the physical
            # vehicle is still paused. Explicitly reissue stopPause in that case.
            if name in keys or paused != current[name]["paused"]:
                sent[name] = time.monotonic()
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
    await _wait_vda_restoration(gateway, wanted, keys, sent=sent)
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
