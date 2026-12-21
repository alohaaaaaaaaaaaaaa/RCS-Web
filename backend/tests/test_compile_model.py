"""compile_model 白名单映射测试（S3 压测实证的 4 条规则 + 结构保留）。"""

from app.application.plant_model.precheck import compile_model


def _min() -> dict:
    return {
        "name": "T",
        "points": [{"name": "A", "position": {"x": 1, "y": 2}, "type": "HALT_POSITION"}],
        "paths": [],
        "locationTypes": [],
        "locations": [],
        "blocks": [],
        "vehicles": [],
        "properties": [],
    }


def test_position_gets_z() -> None:
    out = compile_model(_min())
    assert out["points"][0]["position"]["z"] == 0


def test_properties_key_to_name() -> None:
    m = _min()
    m["vehicles"] = [
        {"name": "V", "properties": [{"key": "k1", "value": "v1"}]}
    ]
    out = compile_model(m)
    props = out["vehicles"][0]["properties"]
    assert props == [{"name": "k1", "value": "v1"}]


def test_envelope_key_null_omitted() -> None:
    m = _min()
    m["vehicles"] = [{"name": "V", "envelopeKey": None, "properties": []}]
    out = compile_model(m)
    assert "envelopeKey" not in out["vehicles"][0]


def test_unknown_v8_fields_stripped() -> None:
    m = _min()
    m["vehicles"] = [
        {"name": "V", "rechargeOperation": "CHARGE", "acceptableOrderTypes": []}
    ]
    out = compile_model(m)
    assert set(out["vehicles"][0].keys()) == {
        "name",
        "maxVelocity",
        "maxReverseVelocity",
        "properties",
    }


def test_layout_layer_preserved() -> None:
    m = _min()
    m["paths"] = [
        {
            "name": "A --- B",
            "srcPointName": "A",
            "destPointName": "B",
            "layout": {"connectionType": "DIRECT", "layerId": 3},
        }
    ]
    m["points"].append({"name": "B", "position": {"x": 5, "y": 5, "z": 0}})
    out = compile_model(m)
    assert out["paths"][0]["layout"]["layerId"] == 3


def test_envelope_converted() -> None:
    m = _min()
    m["paths"] = [
        {
            "name": "A --- B",
            "srcPointName": "A",
            "destPointName": "B",
            "vehicleEnvelopes": [
                {"envelopeKey": "env-1", "vertices": [{"x": 1, "y": 2}, {"x": 3, "y": 4}]}
            ],
        }
    ]
    out = compile_model(m)
    env = out["paths"][0]["vehicleEnvelopes"][0]
    assert env["key"] == "env-1" and env["vertices"][1] == {"x": 3.0, "y": 4.0}


def test_location_links_and_z() -> None:
    m = _min()
    m["locationTypes"] = [{"name": "T", "allowedOperations": ["NOP"]}]
    m["locations"] = [
        {"name": "L", "typeName": "T", "position": {"x": 1, "y": 2},
         "links": [{"pointName": "A"}]}
    ]
    out = compile_model(m)
    assert out["locations"][0]["position"]["z"] == 0
    assert out["locations"][0]["links"] == [{"pointName": "A"}]

def test_envelope_closed_for_kernel() -> None:
    m = _min()
    m["paths"] = [
        {
            "name": "A --- B",
            "srcPointName": "A",
            "destPointName": "B",
            "vehicleEnvelopes": [
                {
                    "envelopeKey": "env-1",
                    "vertices": [{"x": 1, "y": 2}, {"x": 3, "y": 4}, {"x": 5, "y": 2}],
                }
            ],
        }
    ]
    out = compile_model(m)
    vertices = out["paths"][0]["vehicleEnvelopes"][0]["vertices"]
    assert vertices[0] == vertices[-1]
    assert len(vertices) == 4

def test_locked_and_properties_survive_compile() -> None:
    m = _min()
    m["points"][0]["properties"] = [{"key": "dock", "value": "A1"}]
    m["locationTypes"] = [{"name": "T", "allowedOperations": ["NOP"]}]
    m["paths"] = [
        {
            "name": "A --- B",
            "srcPointName": "A",
            "destPointName": "B",
            "locked": True,
            "properties": [{"key": "oneWay", "value": "true"}],
        }
    ]
    m["locations"] = [
        {
            "name": "L",
            "typeName": "T",
            "position": {"x": 1, "y": 2},
            "locked": True,
            "properties": [{"key": "kind", "value": "dock"}],
            "links": [{"pointName": "A"}],
        }
    ]

    out = compile_model(m)

    assert out["points"][0]["properties"] == [{"name": "dock", "value": "A1"}]
    assert out["paths"][0]["locked"] is True
    assert out["paths"][0]["properties"] == [{"name": "oneWay", "value": "true"}]
    assert out["locations"][0]["locked"] is True
    assert out["locations"][0]["properties"] == [{"name": "kind", "value": "dock"}]


def test_location_link_operation_restrictions_survive_recompile() -> None:
    model = _min()
    link = {"pointName": "A", "allowedOperations": ["LOAD", "UNLOAD"]}
    model["locations"] = [{"name": "L", "links": [link]}]
    compiled = compile_model(compile_model(model))
    assert compiled["locations"][0]["links"] == [link]


def test_zero_velocities_survive_compile_and_recompile():
    m = _min()
    m["paths"] = [{"name": "p", "srcPointName": "A", "destPointName": "B",
                   "maxVelocity": 0, "maxReverseVelocity": 0}]
    m["vehicles"] = [{"name": "v", "maxVelocity": 0, "maxReverseVelocity": 0}]
    compiled = compile_model(compile_model(m))
    for group in ("paths", "vehicles"):
        assert compiled[group][0]["maxVelocity"] == compiled[group][0]["maxReverseVelocity"] == 0
