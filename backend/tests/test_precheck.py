"""precheck 单元测试：小模型 + 各类缺陷注入。"""

from __future__ import annotations

import pytest

from app.application.plant_model.precheck import compile_model, has_errors, precheck_model


def base_model() -> dict:
    return {
        "name": "TestPlant",
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}},
            {"name": "B", "position": {"x": 1000, "y": 0}},
            {"name": "C", "position": {"x": 2000, "y": 0}},
        ],
        "paths": [
            {"name": "A-B", "srcPointName": "A", "destPointName": "B", "maxVelocity": 1000,
             "maxReverseVelocity": 0},
            {"name": "B-C", "srcPointName": "B", "destPointName": "C", "maxVelocity": 1000,
             "maxReverseVelocity": 0},
        ],
        "locationTypes": [{"name": "LT", "allowedOperations": ["NOP"]}],
        "locations": [
            {"name": "L1", "typeName": "LT", "position": {"x": 0, "y": 0},
             "links": [{"pointName": "A"}]},
            {"name": "L2", "typeName": "LT", "position": {"x": 2000, "y": 0},
             "links": [{"pointName": "C"}]},
        ],
        "blocks": [{"name": "BK", "type": "SINGLE_VEHICLE_ONLY", "memberNames": ["A-B"]}],
        "vehicles": [{"name": "V1", "envelopeKey": None}],
        "properties": [],
    }


def test_valid_model_passes() -> None:
    issues = precheck_model(base_model())
    assert has_errors(issues) is False
    assert all(i["severity"] == "warning" or i["severity"] == "error" for i in issues)


def test_duplicate_name() -> None:
    m = base_model()
    m["points"].append({"name": "A", "position": {"x": 0, "y": 100}})
    codes = {i["code"] for i in precheck_model(m)}
    assert "P1" in codes


def test_path_missing_point() -> None:
    m = base_model()
    m["paths"].append({"name": "A-X", "srcPointName": "A", "destPointName": "X",
                       "maxVelocity": 1000, "maxReverseVelocity": 0})
    codes = {i["code"] for i in precheck_model(m)}
    assert "P2" in codes


def test_location_without_link() -> None:
    m = base_model()
    m["locations"].append({"name": "L3", "typeName": "LT", "position": {"x": 0, "y": 500},
                           "links": []})
    codes = {i["code"] for i in precheck_model(m)}
    assert "P6" in codes


def test_block_overlap() -> None:
    m = base_model()
    m["blocks"].append({"name": "BK2", "type": "SINGLE_VEHICLE_ONLY", "memberNames": ["A-B"]})
    codes = {i["code"] for i in precheck_model(m)}
    assert "P7" in codes


def test_unknown_location_type() -> None:
    m = base_model()
    m["locations"][0]["typeName"] = "NOPE"
    codes = {i["code"] for i in precheck_model(m)}
    assert "P4" in codes


def test_map_precheck_ignores_vehicle_envelopes() -> None:
    # 车体包络属于车辆/车队适配，不应出现在地图体检里。
    m = base_model()
    m["vehicles"][0]["envelopeKey"] = "ghost"
    codes = {i["code"] for i in precheck_model(m)}
    assert "P8" not in codes


def test_disconnected_network() -> None:
    m = base_model()
    m["points"].append({"name": "D", "position": {"x": 5000, "y": 0}})
    m["locations"].append({"name": "L4", "typeName": "LT", "position": {"x": 5000, "y": 0},
                           "links": [{"pointName": "D"}]})
    codes = {i["code"] for i in precheck_model(m)}
    assert "P9" in codes


def test_compile_strips_editor_fields() -> None:
    draft = {**base_model(), "editor_zoom": 2.5, "editor_extra": {"x": 1}}
    compiled = compile_model(draft)
    assert "editor_zoom" not in compiled
    assert "editor_extra" not in compiled
    for key in ("points", "paths", "locationTypes", "locations", "blocks", "vehicles"):
        assert isinstance(compiled[key], list)


if __name__ == "__main__":
    pytest.main([__file__])


def test_issues_carry_code_and_params_for_translation() -> None:
    from app.application.plant_model.precheck import precheck_model

    issues = precheck_model(
        {"points": [], "paths": [], "locations": [{"name": "Fire door 01", "links": []}]}
    )
    p6 = next(i for i in issues if i["code"] == "P6")
    assert p6["params"] == {"location": "Fire door 01"}
    assert "Fire door 01" in p6["detail"]


@pytest.mark.parametrize(("forward", "reverse"), [
    (0, 0), (-1, 100), (100, -1), (True, 0), (None, 100), ("unknown", 0), (1.2, 0),
])
def test_path_speeds_must_explicitly_allow_at_least_one_direction(forward, reverse):
    m = base_model()
    m["paths"][0].update(maxVelocity=forward, maxReverseVelocity=reverse)
    for model in (m, compile_model(m)):
        issue = next(i for i in precheck_model(model) if i["code"] == "P10")
        assert issue["severity"] == "error"
        assert issue["params"] == {"path": "A-B"}


def test_reverse_only_path_passes_precheck_without_enabling_forward_direction():
    m = base_model()
    m["paths"][0].update(maxVelocity=0, maxReverseVelocity=500)
    compiled = compile_model(m)
    assert compiled["paths"][0]["maxVelocity"] == 0
    assert precheck_model(compiled) == []
