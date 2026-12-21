"""Vehicle eligibility and route scoring shared by dispatch and recovery."""

from __future__ import annotations

import math
from typing import Any

from app.adapters.kernel_client.base import KernelGateway
from app.application.fleet.discovery import get_discovery
from app.application.fleet.model_state import _vda_key
from app.core.config import get_settings


class SelectionError(ValueError):
    """No safe vehicle or route for this request."""

    def __init__(self, detail: str, code: str) -> None:
        super().__init__(detail)
        self.code = code


def destination_name(d: dict[str, Any]) -> str:
    return str(d.get("locationName") or d.get("location") or d.get("pointName") or "")


async def choose_vehicle(
    gateway: KernelGateway, destinations: list[dict[str, Any]], intended: str | None
) -> str:
    """Pick a vehicle that is actually usable for this order.

    Return its name. An unavailable requested vehicle raises SelectionError with
    the reason. Auto scoring: idle > charging > busy; within a tier, lower
    route cost plus a penalty for paths other moving vehicles hold wins.
    """
    if not destinations or any(not destination_name(d).strip() for d in destinations):
        raise SelectionError("每个订单必须有明确的目的地", "INVALID_DESTINATION")
    vehicles = await gateway.list_vehicles()
    model = await gateway.get_plant_model() or {}
    definitions = {v["name"]: v for v in model.get("vehicles") or [] if v.get("name")}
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
    targets_by_index: dict[int, str] = {}
    point_to_dest: dict[str, set[int]] = {}
    all_points: list[str] = []
    for index, d in enumerate(destinations):
        name = destination_name(d)
        location = locations.get(name)
        # 完整模型允许直达点位。旧网关缺少库位或动作元数据时交给内核判断。
        if location is None and "locations" in model and name not in points_map:
            raise SelectionError(f"找不到目的地 {name}", "LOCATION_NOT_FOUND")
        if location and location.get("locked"):
            raise SelectionError(f"目的地 {name} 已锁闭", "LOCATION_LOCKED")
        allowed = operations.get((location or {}).get("typeName"))
        links = (location or {}).get("links") or []
        operation = d.get("operation", "NOP")
        points = [
            str(link["pointName"]) for link in links if link.get("pointName")
            and (not link.get("allowedOperations") or operation in link["allowedOperations"])
        ]
        if (allowed is not None and operation not in allowed) or (links and not points):
            raise SelectionError(f"目的地 {name} 不支持操作 {operation}", "INVALID_OPERATION")
        targets_by_index[index] = name
        for point in points or [name]:
            point_to_dest.setdefault(point, set()).add(index)
            if point not in all_points:
                all_points.append(point)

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

    orders_raw = await gateway.list_transport_orders() or []
    locked_paths = {p["name"] for p in model.get("paths") or [] if p.get("locked")}
    orders_by_name = {str(o.get("name") or ""): o for o in orders_raw}

    TERMINAL_ORDER = {"FINISHED", "FAILED", "WITHDRAWN", "UNROUTABLE"}
    TERMINAL_DRIVE = {"FINISHED", "FAILED", "WITHDRAWN"}
    # 争用软惩罚：大于正常路线成本，小于分层差距
    CONTENTION_PER_PATH = 500_000
    TIER_IDLE = 0
    TIER_CHARGING = 1
    TIER_BUSY = 2

    def order_state(name: str | None) -> str | None:
        if not name:
            return None
        state = (orders_by_name.get(name) or {}).get("state")
        return str(state) if state is not None else None

    def is_auto_order(name: str | None) -> bool:
        # 内核自动单（Park-/Recharge-/TestDrive-/Yield-）会被新订单替换，视作可立即接手
        prefixes = ("Park-", "Recharge-", "TestDrive-", "Yield-")
        return name is not None and name.startswith(prefixes)

    def is_busy(vehicle: dict[str, Any]) -> bool:
        oname = vehicle.get("transportOrder")
        if not oname:
            return False
        state = order_state(oname)
        if state in TERMINAL_ORDER:
            return False
        return not is_auto_order(oname)

    def is_charging(vehicle: dict[str, Any]) -> bool:
        return str(vehicle.get("state") or "") == "CHARGING"

    # 正在移动/占资源的其他车辆当前持有的路径名
    contended = set()
    for v in vehicles:
        moving = (
            str(v.get("procState") or "") == "PROCESSING_ORDER"
            or str(v.get("state") or "") in ("EXECUTING", "PROCESSING", "CHARGING")
        )
        if not moving:
            continue
        for res in (v.get("claimedResources") or []) + (v.get("allocatedResources") or []):
            if res:
                contended.add(str(res))

    async def route_info(vehicle: str) -> tuple[int, set[str], SelectionError | None]:
        if not all_points:
            return 0, set(), None
        try:
            routes = await gateway.compute_routes(vehicle, all_points)
        except Exception as e:
            return 0, set(), SelectionError(f"算路失败: {str(e)[:120]}", "ROUTE_QUERY_FAILED")
        best: dict[int, int] = {}
        step_paths: set[str] = set()
        for route in routes:
            point = str(route.get("destinationPoint") or "")
            steps = route.get("steps") or []
            costs = route.get("costs")
            targets = point_to_dest.get(point)
            if not targets or costs is None or not 0 <= int(costs) < 2**62:
                continue
            if not steps and int(costs) != 0:
                continue
            if any(step.get("path") in locked_paths for step in steps):
                continue
            for dest in targets:
                best[dest] = min(best.get(dest, int(costs)), int(costs))
            for step in steps:
                path = step.get("path")
                if path:
                    step_paths.add(str(path))
        for index, dest_name in targets_by_index.items():
            if index not in best:
                return 0, set(), SelectionError(f"到 {dest_name} 没有可走路线", "ROUTE_UNREACHABLE")
        return sum(best.values()), step_paths, None

    async def point_cost(vehicle: str, point: str) -> int:
        try:
            routes = await gateway.compute_routes(vehicle, [point])
        except Exception:
            return 0
        for route in routes:
            if (
                str(route.get("destinationPoint") or "") == point
                and route.get("costs") is not None
                and int(route["costs"]) < 2**62
            ):
                return int(route["costs"])
        return 0

    async def remaining_busy(vehicle_name: str) -> int:
        """忙车剩余路程近似值，仅用于同层相对排序。"""
        vehicle = next(
            (v for v in vehicles if str(v.get("name") or "") == vehicle_name), {}
        )
        oname = vehicle.get("transportOrder")
        if not oname:
            return 0
        try:
            order = await gateway.get_transport_order(oname)
        except Exception:
            return 0
        for drive in order.get("driveOrders") or []:
            if str(drive.get("state") or "") in TERMINAL_DRIVE:
                continue
            dest = drive.get("destination") or {}
            point = dest.get("pointName") or dest.get("locationName")
            if point:
                return await point_cost(vehicle_name, str(point))
            break
        return 0

    candidates: list[tuple[int, int, str]] = []  # (tier, score, name)
    reasons: list[str] = []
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
        vda = _vda_key(vehicle) or _vda_key(definitions.get(name, {}))
        if vda and (get_settings().mqtt_required or discovery is not None) and (
            discovery is None or not discovery.dispatch_ready(vda)
        ):
            if intended:
                failure = "VEHICLE_OFFLINE"
            reasons.append(f"{name} 缺少最新的可调度车端回报")
            continue
        if order_state(vehicle.get("transportOrder")) in TERMINAL_ORDER:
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
        cost, step_paths, why = await route_info(name)
        if why is not None:
            if failure != "ROUTE_QUERY_FAILED":
                failure = why.code
            if name == intended:
                reasons.append(f"{name} {why}")
            continue
        if name == intended:
            return name

        tier = TIER_IDLE
        if is_charging(vehicle):
            tier = TIER_CHARGING
        elif is_busy(vehicle):
            tier = TIER_BUSY

        score = cost
        if tier == TIER_BUSY:
            score += await remaining_busy(name)

        own_claims = set()
        for res in (vehicle.get("claimedResources") or []) + (
            vehicle.get("allocatedResources") or []
        ):
            if res:
                own_claims.add(str(res))
        clash = (step_paths & contended) - own_claims
        score += len(clash) * CONTENTION_PER_PATH

        if tier == TIER_CHARGING:
            score += 2**40
        elif tier == TIER_BUSY:
            score += 2**50

        candidates.append((tier, score, name))

    if intended:
        raise SelectionError(
            f"指定车辆 {intended} 当前不可执行该订单"
            + (f"：{reasons[0]}" if reasons else ""),
            failure,
        )
    if not candidates:
        detail = "没有可执行的车辆：请先处理车辆位置不匹配、无法出发或路线不通的问题"
        if reasons:
            detail += f"（{reasons[0]}）"
        raise SelectionError(detail, failure)
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][2]
