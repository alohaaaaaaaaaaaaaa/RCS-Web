"""Shared readback checks for initial writes, rollback and recovery."""

from typing import Any

from app.application.plant_model.path_directions import restorable_returns, return_path_markers


def verify_model(compiled: dict[str, Any], fetched: dict[str, Any]) -> dict[str, Any]:
    """发布后核对：名字集 + 关键语义字段（坐标/端点/限速）都要一致。

    kernel 会补计算字段（如 path.length 可能被重算），所以不做整模比较；
    但只比名字集不够——把端点改掉、坐标或限速改掉，校验也会通过。
    """
    keys = ("points", "paths", "locations", "locationTypes", "blocks", "vehicles")

    def name_set(model: dict[str, Any], key: str) -> set[str]:
        return {str(i.get("name")) for i in (model.get(key) or []) if i.get("name")}

    def semantic(model: dict[str, Any], key: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for item in model.get(key) or []:
            name = str(item.get("name"))
            if key == "points":
                payload = {"position": item.get("position"), "type": item.get("type")}
            elif key == "paths":
                payload = {
                    "locked": item.get("locked", False),
                    "srcPointName": item.get("srcPointName"),
                    "destPointName": item.get("destPointName"),
                    "maxVelocity": item.get("maxVelocity"),
                    "maxReverseVelocity": item.get("maxReverseVelocity"),
                    # 标记丢失或被误加会改变重新导入时的编辑语义。
                    "returnOf": return_path_markers(item),
                }
            elif key == "blocks":
                payload = {
                    "type": item.get("type"),
                    "memberNames": sorted(item.get("memberNames") or []),
                }
            elif key == "locations":
                payload = {
                    "locked": item.get("locked", False),
                    "position": item.get("position"),
                    "typeName": item.get("typeName"),
                    # v1 回读会补空 allowedOperations，操作和 link 顺序无语义。
                    "links": sorted(
                        (link["pointName"], sorted(link.get("allowedOperations") or []))
                        for link in item.get("links") or []
                    ),
                }
            elif key == "locationTypes":
                payload = {"allowedOperations": sorted(item.get("allowedOperations") or [])}
            else:
                continue
            # 用数值比较保留精度差异，同时接受 kernel 将 31000.0 原样回读成 31000。
            out[name] = payload
        return out

    diffs = []
    if compiled.get("name") != fetched.get("name"):
        diffs.append("模型名称不一致")
    for key in keys:
        a, b = name_set(compiled, key), name_set(fetched, key)
        if a != b:
            diffs.append(
                f"{key}: 提交{len(a)}/实际{len(b)} "
                f"(missing={sorted(a - b)}, extra={sorted(b - a)})"
            )
        elif key in ("points", "paths", "locations", "locationTypes", "blocks"):
            sa, sb = semantic(compiled, key), semantic(fetched, key)
            changed = [n for n in sa if sa[n] != sb.get(n)]
            if changed:
                diffs.append(f"{key}: 内容与提交不一致 {changed[:5]}")
    if not diffs and (expected := restorable_returns(compiled)):
        # 允许内核对往返同时补全布局或重算长度，但不能使原本可还原的关联断开。
        actual = restorable_returns(fetched)
        lost = [back for back, name in expected.items() if actual.get(back) != name]
        if lost:
            diffs.append(f"paths: 双向路径无法还原 {lost[:5]}")
    return {"ok": not diffs, "detail": "; ".join(diffs)}
