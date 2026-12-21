"""User-facing route sanity checks for a map about to be published.

The static precheck answers "is the model structurally valid?". This module
answers the operator's question: "with the vehicles currently on site, can
they actually leave their points and reach the locations?" It deliberately
uses plain Chinese descriptions; codes are only for diagnostics.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from app.application.plant_model.precheck import path_velocities

Issue = dict[str, Any]


def _build_graph(model: dict[str, Any]) -> tuple[dict[str, set[str]], set[str]]:
    points = {
        str(p.get("name"))
        for p in model.get("points") or []
        if p.get("name")
    }
    adj: dict[str, set[str]] = {name: set() for name in points}
    for path in model.get("paths") or []:
        src = str(path.get("srcPointName") or "")
        dst = str(path.get("destPointName") or "")
        if path.get("locked") or src not in points or dst not in points:
            continue
        forward, reverse = path_velocities(path)
        if min(forward, reverse) < 0:
            continue
        if forward > 0:
            adj[src].add(dst)
        # openTCS can traverse a path in reverse only when the model allows it.
        if reverse > 0:
            adj[dst].add(src)
    return adj, points


def _reachable(adj: dict[str, set[str]], start: str) -> set[str]:
    seen: set[str] = set()
    queue = deque([start])
    while queue:
        node = queue.popleft()
        if node in seen:
            continue
        seen.add(node)
        queue.extend(adj.get(node, ()))
    return seen


def analyze_routes(
    model: dict[str, Any],
    vehicles: list[dict[str, Any]],
    *,
    margin_mm: int = 1000,
) -> list[Issue]:
    """Return friendly, blocking issues for the current fleet/map combination."""
    adj, point_names = _build_graph(model)
    if not point_names:
        return []

    points = {
        str(p.get("name")): p.get("position") or {}
        for p in model.get("points") or []
        if p.get("name")
    }
    xs = [float(p.get("x", 0)) for p in points.values()]
    ys = [float(p.get("y", 0)) for p in points.values()]
    bounds = (min(xs), max(xs), min(ys), max(ys)) if xs and ys else None

    locations = [
        (str(loc.get("name") or "?"), str(link.get("pointName") or ""))
        for loc in model.get("locations") or []
        for link in (loc.get("links") or [])
        if link.get("pointName")
    ]

    issues: list[Issue] = []
    usable_vehicles = [v for v in vehicles if v.get("name")]
    reach_by_vehicle: dict[str, set[str]] = {}

    for vehicle in usable_vehicles:
        name = str(vehicle.get("name"))
        position = vehicle.get("currentPosition")
        level = str(vehicle.get("integrationLevel") or "")
        if not position:
            if level == "TO_BE_UTILIZED":
                issues.append(
                    {
                        "severity": "warning",
                        "code": "R1",
                        "detail": f"车辆 {name} 还没有上报当前位置，发布后无法确认它能否接单",
                        "params": {"vehicle": name},
                    }
                )
            continue
        position = str(position)
        if position not in point_names:
            issues.append(
                {
                    "severity": "error",
                    "code": "R2",
                    "detail": f"车辆 {name} 当前在 {position}，但这个点不在新地图里",
                    "params": {"vehicle": name, "point": position},
                }
            )
            continue

        precise = vehicle.get("precisePosition") or {}
        if bounds and precise:
            try:
                x = float(precise.get("x", 0))
                y = float(precise.get("y", 0))
                min_x, max_x, min_y, max_y = bounds
                out = (
                    x < min_x - margin_mm
                    or x > max_x + margin_mm
                    or y < min_y - margin_mm
                    or y > max_y + margin_mm
                )
                if out:
                    issues.append(
                        {
                            "severity": "error",
                            "code": "R3",
                            "detail": (
                                f"车辆 {name} 上报坐标 ({x:.0f}, {y:.0f}) 不在新地图范围内；"
                                f"内核目前把它映射到 {position}，但这个位置不可信，地图上也看不到它"
                            ),
                            "params": {
                                "vehicle": name,
                                "x": f"{x:.0f}",
                                "y": f"{y:.0f}",
                                "point": position,
                            },
                        }
                    )
                    # 坐标都不可信时，不要再基于这个映射点报“没有驶出的路线”，
                    # 否则用户会看到同一条车既有位置问题又有一条路线问题。
                    continue
            except (TypeError, ValueError):
                pass

        reach = _reachable(adj, position)
        reach_by_vehicle[name] = reach
        if len(adj.get(position, ())) == 0 and len(reach) <= 1:
            issues.append(
                {
                    "severity": "error",
                    "code": "R4",
                    "detail": (
                        f"车辆 {name} 当前在 {position}，但这个点没有驶出的路线，"
                        "发布后它会一直停在这里"
                    ),
                    "params": {"vehicle": name, "point": position},
                }
            )

    reachable_anywhere: set[str] = set()
    for reach in reach_by_vehicle.values():
        reachable_anywhere |= reach

    seen_dead_end_points: set[str] = set()
    for loc_name, point_name in locations:
        if point_name not in point_names:
            continue
        if not adj.get(point_name) and point_name not in seen_dead_end_points:
            seen_dead_end_points.add(point_name)
            issues.append(
                {
                    "severity": "error",
                    "code": "R5",
                    "detail": (
                        f"库位 {loc_name} 的停靠点 {point_name} 没有驶出的路线，"
                        "车辆进去后出不来"
                    ),
                    "params": {"location": loc_name, "point": point_name},
                }
            )
        if reach_by_vehicle and point_name not in reachable_anywhere:
            issues.append(
                {
                    "severity": "error",
                    "code": "R6",
                    "detail": (
                        f"库位 {loc_name} 的停靠点 {point_name} 没有任何可用车辆能到达"
                    ),
                    "params": {"location": loc_name, "point": point_name},
                }
            )

    # Deduplicate identical details while preserving order.
    unique: list[Issue] = []
    seen: set[str] = set()
    for issue in issues:
        detail = issue["detail"]
        if detail in seen:
            continue
        seen.add(detail)
        unique.append(issue)
    return unique


def analyze_map(model: dict[str, Any]) -> list[Issue]:
    """Map-only route sanity: no vehicles, no current fleet positions.

    A map can be drawn and published before any vehicle is on site. This check
    therefore answers only: are the locations mutually reachable, and can a
    vehicle leave every location link point? Non-location dead ends are
    warnings because they may be intentional parking points.
    """
    adj, point_names = _build_graph(model)
    if not point_names:
        return []

    locations = [
        (str(loc.get("name") or "?"), str(link.get("pointName") or ""))
        for loc in model.get("locations") or []
        for link in (loc.get("links") or [])
        if link.get("pointName")
    ]
    issues: list[Issue] = []

    for loc_name, point_name in locations:
        if point_name not in point_names:
            continue
        if not adj.get(point_name):
            issues.append(
                {
                    "severity": "error",
                    "code": "M1",
                    "detail": (
                        f"库位 {loc_name} 的停靠点 {point_name} 没有驶出的路线，"
                        "车辆进去后出不来"
                    ),
                    "params": {"location": loc_name, "point": point_name},
                }
            )

    # 库位之间必须能互相到达，否则这个地图只能服务其中一部分区域。
    unique_links: list[tuple[str, str]] = []
    seen_links: set[tuple[str, str]] = set()
    for loc_name, point_name in locations:
        if (loc_name, point_name) not in seen_links:
            seen_links.add((loc_name, point_name))
            unique_links.append((loc_name, point_name))
    for loc_name, point_name in unique_links:
        if point_name not in point_names:
            continue
        reach = _reachable(adj, point_name)
        unreachable: list[str] = []
        for other_loc, other_point in unique_links:
            if other_loc == loc_name:
                continue
            if other_point in point_names and other_point not in reach:
                unreachable.append(other_loc)
        if unreachable:
            issues.append(
                {
                    "severity": "error",
                    "code": "M2",
                    "detail": (
                        f"库位 {loc_name} 到不了库位 {'、'.join(unreachable)}，"
                        "说明这些库位不在同一个可通行网络里"
                    ),
                    "params": {"location": loc_name, "others": unreachable},
                }
            )

    # 非库位死路/孤立点只提醒，不阻止发布：它可能是停车位或以后要接的点。
    seen_dead: set[str] = set()
    for point_name in point_names:
        if point_name in seen_dead:
            continue
        if not adj.get(point_name):
            seen_dead.add(point_name)
            if not any(point_name == p for _, p in locations):
                issues.append(
                    {
                        "severity": "warning",
                        "code": "M3",
                        "detail": f"点 {point_name} 只有驶入、没有驶出，车辆停在上面会出不来",
                        "params": {"point": point_name},
                    }
                )
    return issues
