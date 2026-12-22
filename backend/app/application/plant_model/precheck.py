"""工厂模型静态校验（发布事务六项预检的静态子集）。

规则（对齐蓝图 §6.1 与 04 编辑器规格 §10）：
  P1 全局重名（kernel 要求 name 全模型唯一）
  P2 路径引用不存在的点
  P3 库位 link 引用不存在的点
  P4 库位引用不存在的 locationType
  P5 block 成员引用不存在的路径
  P6 库位没有 link（无路可达）
  P7 block 成员重叠（同一路径出现在多个 block，语义冲突）
  P9 拓扑连通：所有库位 link 点应属于同一连通分量（多分量=局部断网，警告级）
  P10 路径正反向限速应为非负整数，至少一个方向可通行
  P15 双向连线须一一对应、两端相反，往返均为前进通行

输出：issue 列表 [{severity: error|warning, code, detail}]；存在 error 时禁止发布。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.application.plant_model.path_directions import (
    ReturnPathError,
    expand_return_paths,
    path_velocities,
)

Issue = dict[str, Any]


def _names(items: list[dict[str, Any]]) -> set[str]:
    return {str(i.get("name")) for i in items if i.get("name")}


def name_conflicts(model: dict[str, Any]) -> list[Issue]:
    """P1，展开回程后检查全局重名。发布合入现场车辆后仍需核对一次。"""
    issues: list[Issue] = []
    seen: dict[str, str] = {}
    for kind in ("point", "path", "location", "locationType", "block", "vehicle"):
        for item in model.get(f"{kind}s") or []:
            name = str(item.get("name"))
            if name in seen:
                issues.append({
                    "severity": "error",
                    "code": "P1",
                    "detail": f"重名 '{name}'：{seen[name]} 与 {kind}",
                    "params": {"name": name, "first": seen[name], "second": kind},
                })
            else:
                seen[name] = kind
    return issues


def precheck_model(model: dict[str, Any], *, check_connectivity: bool = True) -> list[Issue]:
    # 保存草稿直接校验原始内容，和编译后的预检共用 P1 重名、P5/P7 区块检查。
    try:
        model = expand_return_paths(model)
    except ReturnPathError as exc:
        return [exc.issue]
    issues = name_conflicts(model)

    points = model.get("points", []) or []
    paths = model.get("paths", []) or []
    locations = model.get("locations", []) or []
    location_types = model.get("locationTypes", []) or []
    blocks = model.get("blocks", []) or []

    point_names = _names(points)
    path_names = _names(paths)
    lt_names = _names(location_types)

    # P2 路径引用不存在的点
    for p in paths:
        for ref in (p.get("srcPointName"), p.get("destPointName")):
            if ref and ref not in point_names:
                issues.append(
                    {
                        "severity": "error",
                        "code": "P2",
                        "detail": f"路径 '{p.get('name')}' 引用了不存在的点 '{ref}'",
                        "params": {"path": str(p.get("name")), "point": str(ref)},
                    }
                )

    # P3 库位 link 引用不存在的点
    for loc in locations:
        for link in loc.get("links", []) or []:
            pn = link.get("pointName")
            if pn and pn not in point_names:
                issues.append(
                    {
                        "severity": "error",
                        "code": "P3",
                        "detail": f"库位 '{loc.get('name')}' 的 link 指向不存在的点 '{pn}'",
                        "params": {"location": str(loc.get("name")), "point": str(pn)},
                    }
                )

    # P4 库位引用不存在的 locationType
    for loc in locations:
        tn = loc.get("typeName")
        if tn and tn not in lt_names:
            issues.append(
                {
                    "severity": "error",
                    "code": "P4",
                    "detail": f"库位 '{loc.get('name')}' 引用了不存在的库位类型 '{tn}'",
                    "params": {"location": str(loc.get("name")), "type": str(tn)},
                }
            )

    # P5 block 成员引用不存在的路径
    for b in blocks:
        for m in b.get("memberNames", []) or []:
            if m not in path_names:
                issues.append(
                    {
                        "severity": "error",
                        "code": "P5",
                        "detail": f"block '{b.get('name')}' 引用了不存在的路径 '{m}'",
                        "params": {"block": str(b.get("name")), "path": str(m)},
                    }
                )

    # P6 库位没有 link
    for loc in locations:
        if not (loc.get("links") or []):
            issues.append(
                {
                    "severity": "warning",
                    "code": "P6",
                    "detail": f"库位 '{loc.get('name')}' 没有任何 link（车辆无法到达）",
                    "params": {"location": str(loc.get("name"))},
                }
            )

    # P7 block 成员重叠
    membership: dict[str, list[str]] = defaultdict(list)
    for b in blocks:
        for m in b.get("memberNames", []) or []:
            membership[m].append(str(b.get("name")))
    for path_name, owners in membership.items():
        if len(owners) > 1:
            issues.append(
                {
                    "severity": "error",
                    "code": "P7",
                    "detail": f"路径 '{path_name}' 同时属于多个 block: {owners}",
                    "params": {"path": path_name, "blocks": ", ".join(owners)},
                }
            )

    # P9 拓扑连通（无向图连通分量；库位 link 点全连通才通过）
    adj: dict[str, set[str]] = defaultdict(set)
    for p in paths:
        s, d = p.get("srcPointName"), p.get("destPointName")
        forward, reverse = path_velocities(p)
        if min(forward, reverse) < 0 or max(forward, reverse) == 0:
            issues.append({
                "severity": "error",
                "code": "P10",
                "detail": f"路径 '{p.get('name')}' 的正反向限速须为非负整数，且至少一个方向大于 0",
                "params": {"path": str(p.get("name"))},
            })
            continue
        if check_connectivity and s and d and not p.get("locked"):
            adj[s].add(d)
            adj[d].add(s)
    if not check_connectivity:
        return issues
    link_points = [
        (lo.get("name"), link.get("pointName"))
        for lo in locations
        for link in (lo.get("links") or [])
        if link.get("pointName")
    ]
    if link_points:
        comp_of: dict[str, int] = {}
        comp_id = 0
        for start in dict.fromkeys([pn for _, pn in link_points]):
            if start in comp_of:
                continue
            comp_id += 1
            stack = [start]
            while stack:
                node = stack.pop()
                if node in comp_of:
                    continue
                comp_of[node] = comp_id
                stack.extend(adj.get(node, set()))
        comps = {comp_of.get(pn) for _, pn in link_points}
        if len(comps) > 1:
            issues.append(
                {
                    "severity": "warning",
                    "code": "P9",
                    "detail": f"库位 link 点分布在 {len(comps)} 个互不连通的网络分量中",
                    "params": {"n": len(comps)},
                }
            )

    return issues


def has_errors(issues: list[Issue]) -> bool:
    return any(i.get("severity") == "error" for i in issues)


def compile_model(draft_payload: dict[str, Any]) -> dict[str, Any]:
    """草稿(超集) → kernel v1 PlantModel（按 DTO 白名单精确映射）。

    S3 压测实证（kernel 端 Jackson FAIL_ON_UNKNOWN_PROPERTIES + 必填校验，
    违规统一报 400 "Could not parse JSON input"，无细节）：
      1) point/location 的 position 必须含 z（TripleTO 必填）→ 补默认 0
      2) 属性在 kernel v1 是 {name, value}，编辑器用 {key, value} → 转换
      3) 车辆 envelopeKey 不能显式 null（DTO 默认 ""）→ 省略
      4) 未知字段（如 rechargeOperation/acceptableOrderTypes 属 v8）→ 剔除
    另外：path/point/location 的 layout（layerId 等）与包络（key/vertices）按 v1 形状保留。
    """
    draft_payload = expand_return_paths(draft_payload)

    def _triple(pos: dict[str, Any] | None) -> dict[str, float]:
        pos = pos or {}
        return {
            "x": float(pos.get("x", 0)),
            "y": float(pos.get("y", 0)),
            "z": float(pos.get("z", 0)),
        }

    def _props(items: Any) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            name = it.get("name", it.get("key"))
            if name is None or "value" not in it:
                continue
            out.append({"name": str(name), "value": str(it["value"])})
        return out

    def _envelopes(items: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for env in items or []:
            if not isinstance(env, dict):
                continue
            key = env.get("key", env.get("envelopeKey"))
            if key is None:
                continue
            vertices = [
                {"x": float(v.get("x", 0)), "y": float(v.get("y", 0))}
                for v in env.get("vertices") or []
            ]
            # openTCS requires the polygon to be explicitly closed.
            if len(vertices) >= 3 and vertices[0] != vertices[-1]:
                vertices.append(dict(vertices[0]))
            out.append({"key": str(key), "vertices": vertices})
        return out

    points = []
    point_pos: dict[str, tuple[float, float]] = {}
    for p in draft_payload.get("points") or []:
        pt: dict[str, Any] = {
            "name": p["name"],
            "position": _triple(p.get("position")),
            "type": p.get("type") or "HALT_POSITION",
            "properties": _props(p.get("properties")),
        }
        layout = p.get("layout") or {}
        if layout:
            pt["layout"] = {
                "layerId": int(layout.get("layerId", 0)),
                "labelOffset": {
                    "x": float((layout.get("labelOffset") or {}).get("x", 0)),
                    "y": float((layout.get("labelOffset") or {}).get("y", 0)),
                },
            }
        points.append(pt)
        pos = p.get("position") or {}
        point_pos[str(p["name"])] = (float(pos.get("x", 0)), float(pos.get("y", 0)))

    import math

    paths = []
    for p in draft_payload.get("paths") or []:
        # 长度：草稿给了用草稿；否则按端点坐标算欧氏距离（S3 实证：length=1 会让 loopback 车卡死）
        if p.get("length"):
            length = int(p["length"])
        else:
            a = point_pos.get(str(p.get("srcPointName")))
            b = point_pos.get(str(p.get("destPointName")))
            length = max(1, int(round(math.hypot(b[0] - a[0], b[1] - a[1])))) if a and b else 1
        forward, reverse = path_velocities(p)
        path: dict[str, Any] = {
            "name": p["name"],
            "srcPointName": p["srcPointName"],
            "destPointName": p["destPointName"],
            "length": length,
            "maxVelocity": forward,
            "maxReverseVelocity": reverse,
            "locked": bool(p.get("locked", False)),
            "properties": _props(p.get("properties")),
        }
        layout = p.get("layout") or {}
        if layout:
            path["layout"] = {
                "connectionType": layout.get("connectionType") or "DIRECT",
                "layerId": int(layout.get("layerId", 0)),
            }
            if controls := layout.get("controlPoints"):
                path["layout"]["controlPoints"] = [
                    {"x": int(c["x"]), "y": int(c["y"])} for c in controls
                ]
        if operations := p.get("peripheralOperations"):
            fields = ("operation", "locationName", "executionTrigger", "completionRequired")
            path["peripheralOperations"] = [
                {key: op[key] for key in fields if key in op} for op in operations
            ]
        envs = _envelopes(p.get("vehicleEnvelopes"))
        if envs:
            path["vehicleEnvelopes"] = envs
        paths.append(path)

    location_types = [
        {
            "name": t["name"],
            "allowedOperations": [str(o) for o in t.get("allowedOperations") or []],
        }
        for t in draft_payload.get("locationTypes") or []
    ]

    locations = []
    for loc in draft_payload.get("locations") or []:
        loc_entry: dict[str, Any] = {
            "name": loc["name"],
            "typeName": loc.get("typeName"),
            "position": _triple(loc.get("position")),
            "locked": bool(loc.get("locked", False)),
            "properties": _props(loc.get("properties")),
            "links": [
                {
                    "pointName": ln["pointName"],
                    **(
                        {"allowedOperations": [str(op) for op in ln["allowedOperations"]]}
                        if ln.get("allowedOperations") else {}
                    ),
                }
                for ln in loc.get("links") or []
                if isinstance(ln, dict) and ln.get("pointName")
            ],
        }
        layout = loc.get("layout") or {}
        if layout:
            loc_entry["layout"] = {
                "layerId": int(layout.get("layerId", 0)),
                "labelOffset": {
                    "x": float((layout.get("labelOffset") or {}).get("x", 0)),
                    "y": float((layout.get("labelOffset") or {}).get("y", 0)),
                },
            }
        locations.append(loc_entry)

    blocks = []
    for b in draft_payload.get("blocks") or []:
        layout = b.get("layout") or {}
        blocks.append(
            {
                "name": b["name"],
                "type": b.get("type") or "SINGLE_VEHICLE_ONLY",
                "memberNames": [str(m) for m in b.get("memberNames") or []],
                "layout": {"color": layout.get("color") or "#FF0000"},
            }
        )

    vehicles = []
    for v in draft_payload.get("vehicles") or []:
        veh: dict[str, Any] = {
            "name": v["name"],
            "maxVelocity": int(v.get("maxVelocity", 1000) or 0),
            "maxReverseVelocity": int(v.get("maxReverseVelocity", 1000) or 0),
            "properties": _props(v.get("properties")),
        }
        env = v.get("envelopeKey")
        if env:  # 不能显式 null；空字符串省略（DTO 默认 ""）
            veh["envelopeKey"] = str(env)
        vehicles.append(veh)

    return {
        "name": draft_payload.get("name") or "unnamed",
        "points": points,
        "paths": paths,
        "locationTypes": location_types,
        "locations": locations,
        "blocks": blocks,
        "vehicles": vehicles,
        "properties": _props(draft_payload.get("properties")),
    }
