"""User-facing route sanity checks for a map about to be published.

The static precheck answers "is the model structurally valid?". This module
answers the operator's question: "with the vehicles currently on site, can
they actually leave their points and reach the locations?" It deliberately
uses plain Chinese descriptions; codes are only for diagnostics.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from app.application.plant_model.path_directions import path_velocities, restorable_returns

Issue = dict[str, Any]
LockedEdge = tuple[str, str, str]  # directed source, destination, path name


def _build_graph(
    model: dict[str, Any], locks: list[LockedEdge] | None = None
) -> tuple[dict[str, set[str]], set[str]]:
    points = {
        str(p.get("name"))
        for p in model.get("points") or []
        if p.get("name")
    }
    adj: dict[str, set[str]] = {name: set() for name in points}
    for path in model.get("paths") or []:
        src = str(path.get("srcPointName") or "")
        dst = str(path.get("destPointName") or "")
        if src not in points or dst not in points:
            continue
        forward, reverse = path_velocities(path)
        if min(forward, reverse) < 0:
            continue
        for a, b, speed in ((src, dst, forward), (dst, src, reverse)):
            if speed <= 0:
                continue
            if not path.get("locked"):
                adj[a].add(b)
            elif locks is not None and a != b:
                locks.append((a, b, str(path.get("name") or "")))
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


def _point_issues(
    model: dict[str, Any],
    active: dict[str, set[str]],
    locks: list[LockedEdge],
    stops: list[tuple[str, str]],
) -> list[Issue]:
    """Classify missing exits without assuming that a vehicle could enter."""
    issues: list[Issue] = []
    incoming = {dest for ends in active.values() for dest in ends}
    attached = {
        str(path.get(key))
        for path in model.get("paths") or []
        for key in ("srcPointName", "destPointName")
    }
    closed_out: dict[str, set[str]] = defaultdict(set)
    closed_in: dict[str, set[str]] = defaultdict(set)
    for src, dst, name in locks:
        closed_out[src].add(name)
        closed_in[dst].add(name)

    for location, point in stops:
        if active[point]:
            continue
        params: dict[str, Any] = {"location": location, "point": point}
        if closed_out[point]:
            params["paths"] = sorted(closed_out[point])
        issues.append({
            "severity": "error",
            "code": "M1",
            "detail": f"库位 {location} 的停靠点 {point} 没有可驶出的路线",
            "params": params,
        })

    for point in sorted(active.keys() - {point for _, point in stops}):
        if active[point]:
            continue
        params = {"point": point}
        if point in incoming:
            code = "M3"
            detail = f"点 {point} 只有驶入、没有驶出，车辆停在上面会出不来"
        elif point not in attached:
            code = "M4"
            detail = f"点 {point} 没有连接任何路径"
        elif closed := closed_in[point] | closed_out[point]:
            code = "M5"
            params["paths"] = sorted(closed)
            detail = f"点 {point} 的通行路径已锁定，无法进出（{'、'.join(params['paths'])}）"
        else:
            code = "M6"
            detail = f"点 {point} 已连接路径，但没有可用的进出路线"
        issues.append({"severity": "warning", "code": code, "detail": detail, "params": params})
    return issues


def _physical_areas(
    possible: dict[str, set[str]], stops: list[tuple[str, str]]
) -> dict[str, int]:
    """Weak connectivity with valid locked paths included, for independent work areas."""
    undirected = {point: ends.copy() for point, ends in possible.items()}
    for src, ends in possible.items():
        for dst in ends:
            undirected[dst].add(src)
    areas: dict[str, int] = {}
    for index, (_, point) in enumerate(stops):
        if point not in areas:
            areas.update(dict.fromkeys(_reachable(undirected, point), index))
    return areas


def _single_unlocks(
    active: dict[str, set[str]], reach: set[str], locks: list[LockedEdge]
) -> dict[str, str | None]:
    """Name a lock only if opening it alone demonstrably restores that route.

    Start at locks crossing the reachable boundary, then follow open edges only.
    Each point is visited at most twice, once for a single explanation and once
    for ambiguity. No separate graph search per locked path is needed.
    """
    pending: deque[tuple[str, str | None]] = deque(
        (dst, path) for src, dst, path in locks if src in reach and dst not in reach
    )
    result: dict[str, str | None] = {}
    while pending:
        point, cause = pending.popleft()
        if point in result:
            if result[point] is None or result[point] == cause:
                continue
            cause = None
        result[point] = cause
        pending.extend((dst, cause) for dst in active[point] if dst not in reach)
    return result


def _areas_connected(
    active: dict[str, set[str]], stops: list[tuple[str, str]], areas: dict[str, int]
) -> bool:
    """Fast path for automatic checks: every stop can reach its area hub and return."""
    reverse: dict[str, set[str]] = defaultdict(set)
    for src, ends in active.items():
        for dst in ends:
            reverse[dst].add(src)
    by_area: dict[int, set[str]] = defaultdict(set)
    for _, point in stops:
        by_area[areas[point]].add(point)
    for index, points in by_area.items():
        hub = stops[index][1]
        if not points <= _reachable(active, hub) or not points <= _reachable(reverse, hub):
            return False
    return True


def _route_summary(code: str, path: str, affected: dict[str, set[str]]) -> Issue:
    n = len(affected)
    targets = len(set().union(*affected.values()))
    params: dict[str, Any] = {"n": n, "targets": targets}
    if code == "M7":
        params["path"] = path
        reason = f"路径 {path} 已锁定"
    elif code == "M8":
        reason = "部分路径已锁定"
    else:
        reason = "路径通行方向限制了库位间的通行"
    return {
        "severity": "error" if code == "M9" else "warning",
        "code": code,
        "detail": f"{reason}，{n} 个出发库位有路线受阻，涉及 {targets} 个目标库位",
        "params": params,
        "details": [
            {"location": name, "others": sorted(others)}
            for name, others in affected.items()
        ],
    }


def _map_issues(model: dict[str, Any], *, grouped: bool) -> list[Issue]:
    locks: list[LockedEdge] = []
    active, points = _build_graph(model, locks)
    if locks and (returns := restorable_returns(model)):
        # 可达性仍按两个有向边计算，锁定提示与解锁原因按编辑器的一条路径统计。
        locks = [(src, dst, returns.get(name, name)) for src, dst, name in locks]
    for point in points:
        active[point].discard(point)  # A self-loop cannot take a vehicle off the point.
    stops = list(dict.fromkeys(
        (str(loc.get("name") or "?"), str(link["pointName"]))
        for loc in model.get("locations") or []
        for link in loc.get("links") or []
        if str(link.get("pointName") or "") in points
    ))
    possible = {point: ends.copy() for point, ends in active.items()}
    for src, dst, _ in locks:
        possible[src].add(dst)

    issues = _point_issues(model, active, locks, stops)
    areas = _physical_areas(possible, stops)
    representatives = [stops[index][0] for index in sorted(set(areas.values()))]
    if grouped and len(representatives) > 1:
        issues.append({
            "severity": "warning",
            "code": "P9",
            "detail": f"库位停靠点分布在 {len(representatives)} 个独立区域，跨区域无法通行",
            "params": {"n": len(representatives), "locations": representatives},
        })
    if grouped and _areas_connected(active, stops, areas):
        return issues

    groups: dict[tuple[str, str], dict[str, set[str]]] = {}
    for location, point in stops:
        reach = _reachable(active, point)
        missing = [(name, dst) for name, dst in stops if name != location and dst not in reach]
        if not missing:
            continue
        unlocked = _reachable(possible, point) if locks else reach
        if not grouped:
            others = list(dict.fromkeys(name for name, _ in missing))
            blocked = any(areas[point] == areas[dst] and dst not in unlocked for _, dst in missing)
            issues.append({
                "severity": "error" if blocked else "warning",
                "code": "M2",
                "detail": f"库位 {location} 到不了库位 {'、'.join(others)}",
                "params": {"location": location, "others": others},
            })
            continue
        single = _single_unlocks(active, reach, locks)
        for name, dst in missing:
            if areas[point] != areas[dst]:
                continue  # P9 already covers all pairs in independent areas.
            if dst not in unlocked:
                key = ("M9", "")
            elif path_name := single.get(dst):
                key = ("M7", path_name)
            else:
                key = ("M8", "")
            groups.setdefault(key, {}).setdefault(location, set()).add(name)
    issues.extend(_route_summary(code, path, pairs) for (code, path), pairs in groups.items())
    return issues


def analyze_map(model: dict[str, Any]) -> list[Issue]:
    """Map-only diagnostics with individual M2 rows for existing API clients."""
    return _map_issues(model, grouped=False)


def publish_route_issues(model: dict[str, Any]) -> list[Issue]:
    """Group route diagnostics by cause and keep the affected locations as details."""
    return _map_issues(model, grouped=True)
