"""Validate transport requests. The kernel owns assignment and route scoring."""

from __future__ import annotations

import math
from typing import Any, NamedTuple

from app.adapters.kernel_client.admission import GuardUnavailable
from app.adapters.kernel_client.base import KernelGateway
from app.application.fleet.admission import ensure_current_admission
from app.application.fleet.discovery import get_discovery
from app.application.fleet.model_state import TERMINAL_ORDER_STATES, VdaRegistry, VehicleStateError


class PreflightError(ValueError):
    """The order failed validation before submission to the kernel."""

    def __init__(self, detail: str, code: str) -> None:
        super().__init__(detail)
        self.code = code


def destination_name(d: dict[str, Any]) -> str:
    return str(d.get("locationName") or d.get("location") or d.get("pointName") or "")


class _Stop(NamedTuple):
    name: str
    points: tuple[str, ...]


def _usable(route: dict[str, Any], locked_paths: set[str]) -> bool:
    cost = route.get("costs")
    steps = route.get("steps") or []
    return (
        isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 2**62
        and (bool(steps) or cost == 0)
        and not any(step.get("path") in locked_paths for step in steps)
    )


async def _route_problem(
    gateway: KernelGateway, vehicle: str, stops: list[_Stop], locked_paths: set[str],
) -> PreflightError | None:
    """Carry all reachable stopping points forward, respecting one-way paths.

    Only the first query starts at the vehicle. A location can have several links,
    and the closest link may be a dead end for the rest of this order.
    """
    origins: list[str | None] = [None]
    cache: dict[tuple[str | None, tuple[str, ...]], set[str]] = {}
    uncertain = False
    for index, stop in enumerate(stops):
        reachable: set[str] = set()
        for source in origins:
            key = (source, stop.points)
            if key not in cache:
                try:
                    routes = await gateway.compute_routes(vehicle, list(stop.points), source)
                except Exception:
                    # Another link may still yield a complete route for this vehicle.
                    uncertain = True
                    continue
                cache[key] = {
                    str(r["destinationPoint"]) for r in routes
                    if r.get("destinationPoint") in stop.points and _usable(r, locked_paths)
                }
            reachable.update(cache[key])
            if len(reachable) == len(stop.points):
                break
        if not reachable:
            if uncertain:
                return PreflightError("无法核实完整路线，请稍后重试", "ROUTE_QUERY_FAILED")
            origin = f"从 {stops[index - 1].name} " if index else ""
            return PreflightError(f"{origin}到 {stop.name} 没有可走路线", "ROUTE_UNREACHABLE")
        origins = [point for point in stop.points if point in reachable]
    return None


async def validate_dispatch(
    gateway: KernelGateway, destinations: list[dict[str, Any]], intended: str | None
) -> None:
    """Check the requested vehicle or stop at the first eligible candidate.

    The kernel assigns the order and rechecks admission at assignment time,
    including for an explicitly requested vehicle.
    """
    if not destinations or any(not destination_name(d).strip() for d in destinations):
        raise PreflightError("每个订单必须有明确的目的地", "INVALID_DESTINATION")
    vehicles = await gateway.list_vehicles()
    model = await gateway.get_plant_model() or {}
    registry = VdaRegistry(model)
    discovery = get_discovery()
    locations = {str(loc["name"]): loc for loc in model.get("locations") or [] if loc.get("name")}
    operations = {
        t["name"]: t["allowedOperations"] for t in model.get("locationTypes") or []
        if t.get("name") and isinstance(t.get("allowedOperations"), list)
    }
    points_map = {
        str(p.get("name")): p.get("position") or {}
        for p in model.get("points") or []
        if p.get("name")
    }
    # 同一库位的装货和卸货可能分别限制在不同停车点。
    targets: list[_Stop] = []
    for d in destinations:
        name = destination_name(d)
        location = locations.get(name)
        # 完整模型允许直达点位。旧网关缺少库位或动作元数据时交给内核判断。
        if location is None and "locations" in model and name not in points_map:
            raise PreflightError(f"找不到目的地 {name}", "LOCATION_NOT_FOUND")
        if location and location.get("locked"):
            raise PreflightError(f"目的地 {name} 已锁闭", "LOCATION_LOCKED")
        allowed = operations.get((location or {}).get("typeName"))
        links = (location or {}).get("links") or []
        operation = d.get("operation", "NOP")
        points = [
            str(link["pointName"]) for link in links if link.get("pointName")
            and (not link.get("allowedOperations") or operation in link["allowedOperations"])
        ]
        if (allowed is not None and operation not in allowed) or (links and not points):
            raise PreflightError(f"目的地 {name} 不支持操作 {operation}", "INVALID_OPERATION")
        targets.append(_Stop(name, tuple(dict.fromkeys(points or [name]))))

    xs = [float(p.get("x", 0)) for p in points_map.values()]
    ys = [float(p.get("y", 0)) for p in points_map.values()]
    bounds = (min(xs), max(xs), min(ys), max(ys)) if xs and ys else None

    def position_problem(vehicle: dict[str, Any]) -> str | None:
        if not points_map:
            return None
        position = vehicle.get("currentPosition")
        if not position:
            return "没有上报当前位置"
        if str(position) not in points_map:
            return f"当前点 {position} 不在新地图里"
        precise = vehicle.get("precisePosition") or {}
        if bounds and precise:
            try:
                x = float(precise.get("x", 0))
                y = float(precise.get("y", 0))
                min_x, max_x, min_y, max_y = bounds
                if (
                    not math.isfinite(x) or not math.isfinite(y)
                    or x < min_x - 1000
                    or x > max_x + 1000
                    or y < min_y - 1000
                    or y > max_y + 1000
                ):
                    return "上报坐标不在当前地图范围内"
            except (TypeError, ValueError):
                return "上报坐标无效"
        return None

    releasing = {
        o.get("name") for o in await gateway.list_transport_orders()
        if o.get("name") and o.get("state") in TERMINAL_ORDER_STATES
    }
    locked_paths = {p["name"] for p in model.get("paths") or [] if p.get("locked")}

    reasons: list[str] = []
    route_error: PreflightError | None = None
    failure = "VEHICLE_NOT_FOUND" if intended else "NO_AVAILABLE_VEHICLE"
    for vehicle in vehicles:
        name = str(vehicle.get("name") or "")
        if not name:
            continue
        level = str(vehicle.get("integrationLevel") or "")
        state = str(vehicle.get("state") or "")
        if intended and intended != name:
            continue
        if intended:
            offline = state in ("UNKNOWN", "UNAVAILABLE", "OFFLINE")
            failure = "VEHICLE_OFFLINE" if offline else "NO_AVAILABLE_VEHICLE"
        if vehicle.get("paused") is not False:
            reasons.append(f"{name} 已暂停或暂停状态未知")
            continue
        props = vehicle.get("properties") or {}
        if isinstance(props, dict) and str(props.get("vda5050:paused")).lower() == "true":
            reasons.append(f"{name} 车端尚未恢复")
            continue
        try:
            vda = registry.binding(vehicle)
        except VehicleStateError as exc:
            reasons.append(str(exc))
            continue
        if vda and (discovery is None or not discovery.dispatch_ready(vda)):
            if intended:
                failure = "VEHICLE_OFFLINE"
            reasons.append(f"{name} 缺少最新的可调度车端回报")
            continue
        if vehicle.get("transportOrder") in releasing:
            reasons.append(f"{name} 正在释放上一张订单")
            continue
        if level != "TO_BE_UTILIZED":
            if name == intended:
                reasons.append(f"{name} 未参与调度")
            continue
        if state not in ("IDLE", "EXECUTING", "CHARGING"):
            if name == intended:
                reasons.append(f"{name} 当前状态为 {state}")
            continue
        problem = position_problem(vehicle)
        if problem:
            if name == intended:
                reasons.append(f"{name} {problem}")
            continue
        why = await _route_problem(gateway, name, targets, locked_paths)
        if why is not None:
            if failure != "ROUTE_QUERY_FAILED":
                route_error = why
                failure = why.code
            if name == intended:
                reasons.append(f"{name} {why}")
            continue
        try:
            await ensure_current_admission(gateway)
        except GuardUnavailable as exc:
            raise PreflightError(
                "调度内核的车辆准入检查尚未就绪，订单未下发", "DISPATCH_GUARD_UNAVAILABLE"
            ) from exc
        # Long multi-stop route checks may span a new report, timeout or model session.
        if vda and (discovery is None or not discovery.dispatch_ready(vda)):
            if intended:
                failure = "VEHICLE_OFFLINE"
            reasons.append(f"{name} 在预检时车端状态已变化")
            continue
        return

    if intended:
        raise PreflightError(
            f"指定车辆 {intended} 当前不可执行该订单"
            + (f"：{reasons[0]}" if reasons else ""),
            failure,
        )
    if route_error is not None:
        raise route_error
    detail = "没有可执行的车辆：请先处理车辆位置不匹配、无法出发或路线不通的问题"
    if reasons:
        detail += f"（{reasons[0]}）"
    raise PreflightError(detail, failure)
