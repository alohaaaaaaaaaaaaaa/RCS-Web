"""地图编辑器、发布入队和内核写入前共用的地图检查。"""

from typing import Any

from app.application.plant_model.path_directions import ReturnPathError
from app.application.plant_model.precheck import Issue, compile_model, precheck_model
from app.application.plant_model.reachability import publish_route_issues


def check_for_publish(payload: dict[str, Any]) -> tuple[dict[str, Any], list[Issue]]:
    """检查同一份编译结果，不依赖车辆、内核或可变的草稿。"""
    try:
        model = compile_model(payload)
        # 发布时由路线检查区分独立区域、方向及锁定，不再重复显示无向图的 P9。
        issues = precheck_model(model, check_connectivity=False)
    except ReturnPathError as exc:
        # 双向关联错误无需降级为 HTTP 422。没有可靠的编译结果时也不推算路线问题。
        return {}, [exc.issue]
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        raise ValueError(f"地图编译失败，无法检查发布条件（{exc}）") from exc

    # 空白、未完成的模型可以保存为草稿或版本，但不能发布到现场。
    required = [
        ("points", "P11", "地图没有任何点位，不能发布"),
        ("paths", "P12", "地图没有任何路径，不能发布"),
        ("locations", "P13", "地图没有任何库位，不能发布"),
    ]
    for field, code, detail in required:
        if not model[field]:
            issues.append({"severity": "error", "code": code, "detail": detail, "params": {}})
    if model["locations"] and not any(loc["links"] for loc in model["locations"]):
        issues.append({
            "severity": "error",
            "code": "P14",
            "detail": "地图没有关联停靠点的库位，不能发布",
            "params": {},
        })
    issues.extend(publish_route_issues(model))
    return model, issues
