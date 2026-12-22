"""双向道路的草稿格式和 openTCS 前进路径之间的转换。"""

from collections import Counter, defaultdict
from typing import Any

RETURN_OF = "rcs:returnOf"


class ReturnPathError(ValueError):
    """无法安全展开的双向路径，保留名称供编辑器定位。"""

    def __init__(self, path: str | None, detail: str) -> None:
        super().__init__(detail)
        self.issue: dict[str, Any] = {
            "severity": "error",
            "code": "P15",
            "detail": detail,
            "params": {"path": path if isinstance(path, str) and path.strip() else "?"},
        }


def path_velocities(path: dict[str, Any]) -> tuple[int, int]:
    """A zero disables one direction. Invalid values must never open a route."""
    def speed(value: Any) -> int:
        if isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
            return -1
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return -1

    return speed(path.get("maxVelocity", 1000)), speed(path.get("maxReverseVelocity", 0))


def return_path_markers(path: dict[str, Any]) -> list[Any]:
    """保留缺值和重复标记，避免属性归一化后把无效关联当成独立路径。"""
    props = path.get("properties")
    if not isinstance(props, list):
        return []
    return [
        prop.get("value")
        for prop in props
        if isinstance(prop, dict) and prop.get("name", prop.get("key")) == RETURN_OF
    ]


def _return_layout(layout: dict[str, Any] | None) -> dict[str, Any] | None:
    """沿同一条曲线回程时，控制点从另一端开始。"""
    if layout and layout.get("controlPoints"):
        return {**layout, "controlPoints": list(reversed(layout["controlPoints"]))}
    return layout


def _check_two_way_path(path: dict[str, Any]) -> None:
    name = path.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ReturnPathError(None, "双向连线缺少有效的路径名称")
    src, dest = path.get("srcPointName"), path.get("destPointName")
    if src == dest or not all(isinstance(p, str) and p.strip() for p in (src, dest)):
        raise ReturnPathError(name, f"双向路径 '{name}' 需要两个不同的端点")
    layout = path.get("layout")
    if layout is not None and (
        not isinstance(layout, dict) or not isinstance(layout.get("controlPoints", []), list)
    ):
        raise ReturnPathError(name, f"双向路径 '{name}' 的布局无效")
    forward, reverse = path_velocities(path)
    if "maxVelocity" not in path or forward <= 0 or reverse != 0:
        raise ReturnPathError(name, f"双向路径 '{name}' 的前进限速必须大于 0，倒车限速必须为 0")


def _envelopes(path: dict[str, Any]) -> list[dict[str, Any]]:
    # 包络按车辆类型标识匹配，内部多边形的顶点顺序仍有意义。
    values = path.get("vehicleEnvelopes", [])
    if not isinstance(values, list) or not all(isinstance(e, dict) for e in values):
        raise ReturnPathError(path["name"], f"双向路径 '{path['name']}' 的包络格式无效")
    return sorted(values, key=lambda e: str(e.get("key", e.get("envelopeKey"))))


def restorable_returns(model: dict[str, Any], *, strict: bool = False) -> dict[str, str]:
    """返回回程名到去程名的映射。编译时拒绝错误关联，读旧快照时仅保留完整的配对。"""
    paths = model.get("paths") or []
    marked = [(p, keys) for p in paths if (keys := return_path_markers(p))]
    if not marked:
        return {}
    targets = Counter(k for _, keys in marked for k in keys if isinstance(k, str))
    by_name: dict[str, dict[str, Any] | None] = {}
    for p in paths:
        name = str(p.get("name"))
        by_name[name] = p if name not in by_name else None
    owners: dict[str, list[int]] = defaultdict(list)
    for i, block in enumerate(model.get("blocks") or []):
        for member in block.get("memberNames") or []:
            owners[member].append(i)

    result = {}
    for back, keys in marked:
        back_name = back.get("name")
        try:
            _check_two_way_path(back)
            name = keys[0]
            if len(keys) != 1 or not isinstance(name, str) or not name.strip():
                raise ReturnPathError(back_name, f"回程路径 '{back_name}' 需要唯一有效的去程名称")
            # 重名由 P1 报告，不能任选一条路径还原。
            if by_name[back_name] is None or (name in by_name and by_name[name] is None):
                continue
            outbound = by_name.get(name)
            if (
                outbound is None or targets[name] != 1 or back_name in targets
                or return_path_markers(outbound)
                or "returnPathName" in outbound or "returnPathName" in back
            ):
                raise ReturnPathError(back_name, f"回程路径 '{back_name}' 的去程关联 '{name}' 无效")
            _check_two_way_path(outbound)
            if (
                outbound["srcPointName"] != back["destPointName"]
                or outbound["destPointName"] != back["srcPointName"]
                or path_velocities(outbound) != path_velocities(back)
                or bool(outbound.get("locked")) != bool(back.get("locked"))
                or owners.get(name) != owners.get(back_name)
                or outbound.get("length") != back.get("length")
                or _return_layout(outbound.get("layout")) != back.get("layout")
                or _envelopes(outbound) != _envelopes(back)
                or len(back["properties"]) != 1
                or back.get("peripheralOperations")
            ):
                raise ReturnPathError(
                    back_name, f"双向路径 '{name}' 和 '{back_name}' 的端点或通行配置不匹配"
                )
            if len(owners.get(name, [])) <= 1:  # 重叠的区块由 P7 报告。
                result[back["name"]] = name
        except ReturnPathError:
            if strict:
                raise
    return result


def expand_return_paths(model: dict[str, Any]) -> dict[str, Any]:
    """编辑器的一条双向连线对应内核两条正向路径。原生模型和版本快照可直接回放。"""
    paths = model.get("paths") or []
    restorable_returns(model, strict=True)
    if not any("returnPathName" in path for path in paths):
        return model

    expanded = []
    partners: dict[str, str] = {}
    for path in paths:
        if "returnPathName" not in path:
            expanded.append(path)
            continue
        outbound = path.copy()
        _check_two_way_path(outbound)
        name = outbound["name"]
        back = outbound.pop("returnPathName")
        if not isinstance(back, str) or not back.strip():
            raise ReturnPathError(name, f"双向路径 '{name}' 的回程名称必须是非空字符串")

        partners[name] = back
        partners[back] = name
        expanded.append(outbound)
        # 回程沿用几何与封锁配置。设备方向、动作等去程属性不能直接复制到回程。
        return_path = {
            **outbound,
            "name": back,
            "srcPointName": outbound.get("destPointName"),
            "destPointName": outbound.get("srcPointName"),
            "properties": [{"name": RETURN_OF, "value": name}],
        }
        return_path.pop("peripheralOperations", None)
        if "layout" in outbound:
            return_path["layout"] = _return_layout(outbound["layout"])
        expanded.append(return_path)

    blocks = []
    for block in model.get("blocks") or []:
        members = list(block.get("memberNames") or [])
        present = set(members)
        for member in block.get("memberNames") or []:
            if (partner := partners.get(member)) and partner not in present:
                members.append(partner)
                present.add(partner)
        blocks.append({**block, "memberNames": members})
    return {**model, "paths": expanded, "blocks": blocks}
