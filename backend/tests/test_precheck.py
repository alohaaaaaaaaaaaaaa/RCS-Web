"""precheck 单元测试：小模型 + 各类缺陷注入。"""

from __future__ import annotations

import pytest

from app.application.plant_model.precheck import compile_model, has_errors, precheck_model
from app.application.plant_model.publish_check import check_for_publish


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


def test_return_path_is_forward_only_and_preserves_the_draft():
    model = base_model()
    path = model["paths"][0]
    path.update(
        returnPathName="return",
        maxVelocity=750,
        locked=True,
        length=3200,
        layout={"layerId": 2},
        properties=[{"key": "vda5050:orientation.forward", "value": "180"}],
        vehicleEnvelopes=[{"key": "fork", "vertices": [{"x": 1, "y": 2}]}],
    )
    compiled = compile_model(model)
    outbound, back, _ = compiled["paths"]
    assert "returnPathName" not in outbound
    assert outbound["name"] == "A-B"
    assert outbound["maxVelocity"] == 750 and outbound["maxReverseVelocity"] == 0
    assert outbound["properties"] == [{"name": "vda5050:orientation.forward", "value": "180"}]
    assert back == {
        **outbound,
        "name": "return",
        "srcPointName": "B",
        "destPointName": "A",
        "properties": [{"name": "rcs:returnOf", "value": "A-B"}],
    }
    assert compiled["blocks"][0]["memberNames"] == ["A-B", "return"]
    assert len(model["paths"]) == 2 and path["returnPathName"] == "return"
    assert model["blocks"][0]["memberNames"] == ["A-B"]
    assert compile_model(compiled) == compiled


def test_publish_checks_the_whole_return_route_and_block_membership():
    model = base_model()
    model["paths"][0]["returnPathName"] = "B-A"
    model["blocks"][0]["memberNames"].append("B-A")
    assert has_errors(check_for_publish(model)[1])
    model["paths"][1]["returnPathName"] = "C-B"
    assert precheck_model(model) == []
    compiled, issues = check_for_publish(model)
    assert issues == []
    assert len(compiled["blocks"]) == 1
    assert compiled["blocks"][0]["memberNames"] == ["A-B", "B-A"]
    model["blocks"].append({"name": "Other", "memberNames": ["B-A"]})
    assert any(i["code"] == "P7" for i in precheck_model(model))


@pytest.mark.parametrize("name", ["A-B", "B-C", "A", "BK", "L2", "V1", "C-B"])
def test_return_path_requires_a_unique_name(name):
    model = base_model()
    model["paths"][0]["returnPathName"] = name
    model["paths"][1]["returnPathName"] = "C-B"
    for issues in (precheck_model(model), check_for_publish(model)[1]):
        assert any(i["code"] == "P1" and i["params"]["name"] == name for i in issues)


@pytest.mark.parametrize("changes", [
    {"returnPathName": None}, {"returnPathName": "  "}, {"returnPathName": 7},
    {"name": ""}, {"destPointName": "A"}, {"srcPointName": None}, {"destPointName": ""},
    {"maxVelocity": 0}, {"maxVelocity": None}, {"maxReverseVelocity": 500},
    {"maxReverseVelocity": -1}, {},
])
def test_invalid_return_path_is_rejected_on_save_and_publish(changes):
    model = base_model()
    path = model["paths"][0]
    path["returnPathName"] = "B-A"
    if not changes:
        del path["maxVelocity"]
    path.update(changes)
    issue = precheck_model(model)[0]
    assert issue["code"] == "P15" and issue["severity"] == "error"
    assert issue["params"] == {"path": path["name"] or "?"}
    assert check_for_publish(model) == ({}, [issue])
    with pytest.raises(ValueError, match=issue["detail"]):
        compile_model(model)


def test_explicit_blocks_cover_both_directions_without_creating_new_blocks():
    model = base_model()
    model["paths"][0]["returnPathName"] = "B-A"
    model["blocks"][0].update(type="SAME_DIRECTION_ONLY", memberNames=["B-A"])
    compiled = compile_model(model)
    assert compiled["blocks"][0]["memberNames"] == ["B-A", "A-B"]
    assert compiled["blocks"][0]["type"] == "SAME_DIRECTION_ONLY"
    assert not has_errors(precheck_model(compiled))
    model["blocks"] = []
    assert compile_model(model)["blocks"] == []


def test_manual_opposite_paths_and_reverse_travel_remain_independent():
    model = base_model()
    model["paths"][0]["maxReverseVelocity"] = 500
    model["paths"].append({
        "name": "B-A", "srcPointName": "B", "destPointName": "A",
        "maxVelocity": 300, "maxReverseVelocity": 0, "locked": True,
    })
    compiled = compile_model(model)
    assert precheck_model(compiled) == []
    assert len(compiled["paths"]) == 3
    assert compiled["paths"][0]["maxReverseVelocity"] == 500
    assert compiled["paths"][-1]["locked"]
    assert all(not path["properties"] for path in compiled["paths"])
    assert compiled["blocks"][0]["memberNames"] == ["A-B"]


@pytest.mark.parametrize("changes", [
    {"properties": [{"key": "rcs:returnOf", "value": "missing"}]},
    {"properties": [{"name": "rcs:returnOf", "value": "B-A"}]},
    {"properties": [{"name": "rcs:returnOf"}]},
    {"properties": [{"name": "rcs:returnOf", "value": 7}]},
    {"properties": [{"name": "rcs:returnOf", "value": "A-B"}] * 2},
    {"returnPathName": "another"}, {"destPointName": "C"}, {"locked": True},
    {"maxReverseVelocity": 500}, {"maxVelocity": 750}, {"layout": {"layerId": 7}},
    {"length": 2345}, {"vehicleEnvelopes": [{"key": "other", "vertices": []}]},
    {"peripheralOperations": [{"operation": "open"}]},
])
def test_invalid_return_markers_cannot_survive_compilation(changes):
    model = base_model()
    model["paths"][0]["returnPathName"] = "B-A"
    native = compile_model(model)
    native["paths"][1].update(changes)
    issue = precheck_model(native)[0]
    assert issue["code"] == "P15" and issue["params"] == {"path": "B-A"}
    assert check_for_publish(native) == ({}, [issue])


@pytest.mark.parametrize("conflict", ["cycle", "many", "mixed", "block"])
def test_return_association_is_one_to_one(conflict):
    model = base_model()
    model["paths"][0]["returnPathName"] = "B-A"
    native = compile_model(model)
    outbound, back, _ = native["paths"]
    if conflict == "cycle":
        outbound["properties"] = [{"key": "rcs:returnOf", "value": "B-A"}]
    elif conflict == "many":
        native["paths"].append({**back, "name": "duplicate"})
        native["blocks"][0]["memberNames"].append("duplicate")
    elif conflict == "mixed":
        outbound["returnPathName"] = "second"
    else:
        native["blocks"][0]["memberNames"].remove("B-A")
    issue = precheck_model(native)[0]
    assert issue["code"] == "P15"
    assert check_for_publish(native) == ({}, [issue])


def test_native_pair_ignores_path_and_envelope_order():
    model = base_model()
    model["paths"][0].update(
        returnPathName="B-A",
        vehicleEnvelopes=[{"key": "small"}, {"key": "large"}],
    )
    native = compile_model(model)
    back = native["paths"][1]
    back["properties"] = [{"key": "rcs:returnOf", "value": "A-B"}]
    back["vehicleEnvelopes"].reverse()
    native["paths"].reverse()
    assert precheck_model(native) == []
    assert compile_model(native)["paths"][1]["properties"] == [
        {"name": "rcs:returnOf", "value": "A-B"},
    ]


def test_two_way_control_points_follow_travel_and_device_actions_stay_directional():
    draft = base_model()
    controls = [{"x": 80, "y": 75}, {"x": 980, "y": 75}]
    op = {"operation": "open", "locationName": "L1", "executionTrigger": "AFTER_ALLOCATION",
          "completionRequired": True}
    draft["paths"][0].update(
        returnPathName="B-A", layout={"connectionType": "BEZIER_3", "controlPoints": controls},
        peripheralOperations=[op],
    )
    native = compile_model(draft)
    out, back, _ = native["paths"]
    assert out["peripheralOperations"] == [op]
    assert "peripheralOperations" not in back
    assert out["layout"]["controlPoints"] == controls
    assert back["layout"]["controlPoints"] == controls[::-1]
    assert compile_model(native) == native
    back["layout"]["controlPoints"].reverse()
    assert precheck_model(native)[0]["code"] == "P15"
