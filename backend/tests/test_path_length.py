"""路径长度编译测试：无 length 时按端点坐标计算。"""

from app.application.plant_model.precheck import compile_model


def test_length_computed_from_points() -> None:
    m = {
        "name": "T",
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}, "type": "HALT_POSITION"},
            {"name": "B", "position": {"x": 3000, "y": 4000}, "type": "HALT_POSITION"},
        ],
        "paths": [
            {"name": "A --- B", "srcPointName": "A", "destPointName": "B"}
        ],
        "locationTypes": [],
        "locations": [],
        "blocks": [],
        "vehicles": [],
        "properties": [],
    }
    out = compile_model(m)
    assert out["paths"][0]["length"] == 5000  # 3-4-5 三角形


def test_length_from_draft_kept() -> None:
    m = {
        "name": "T",
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}, "type": "HALT_POSITION"},
            {"name": "B", "position": {"x": 3000, "y": 4000}, "type": "HALT_POSITION"},
        ],
        "paths": [
            {"name": "A --- B", "srcPointName": "A", "destPointName": "B", "length": 1234}
        ],
        "locationTypes": [],
        "locations": [],
        "blocks": [],
        "vehicles": [],
        "properties": [],
    }
    out = compile_model(m)
    assert out["paths"][0]["length"] == 1234
