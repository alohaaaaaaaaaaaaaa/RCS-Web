"""Directed route sanity for publishing and runtime status."""

from __future__ import annotations

from app.application.plant_model.reachability import analyze_routes


def model(*, reverse: bool = False) -> dict:
    return {
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}},
            {"name": "B", "position": {"x": 1000, "y": 0}},
            {"name": "C", "position": {"x": 2000, "y": 0}},
        ],
        "paths": [
            {
                "name": "A-B",
                "srcPointName": "A",
                "destPointName": "B",
                "maxVelocity": 1000,
                "maxReverseVelocity": 1000 if reverse else 0,
            },
            {
                "name": "B-C",
                "srcPointName": "B",
                "destPointName": "C",
                "maxVelocity": 1000,
                "maxReverseVelocity": 0,
            },
        ],
        "locations": [{"name": "L", "links": [{"pointName": "B"}]}],
    }


def vehicle(name: str = "V1", point: str = "A", **extra) -> dict:
    return {
        "name": name,
        "currentPosition": point,
        "integrationLevel": "TO_BE_UTILIZED",
        **extra,
    }


def test_vehicle_at_dead_end_is_blocking() -> None:
    issues = analyze_routes(model(), [vehicle(point="C")])
    assert any(i["code"] == "R4" for i in issues)
    assert any("C" in i["detail"] for i in issues)


def test_location_at_dead_end_is_blocking() -> None:
    m = model()
    m["locations"][0]["links"] = [{"pointName": "C"}]
    issues = analyze_routes(m, [vehicle()])
    assert any(i["code"] == "R5" for i in issues)


def test_vehicle_outside_map_bounds_is_blocking() -> None:
    issues = analyze_routes(
        model(), [vehicle(precisePosition={"x": 25000, "y": 9000, "z": 0})]
    )
    assert any(i["code"] == "R3" for i in issues)


def test_bidirectional_path_has_no_route_issues() -> None:
    issues = analyze_routes(model(reverse=True), [vehicle()])
    assert not [i for i in issues if i["severity"] == "error"]


def test_outside_position_suppresses_dead_end_noise() -> None:
    issues = analyze_routes(
        model(), [vehicle(point="C", precisePosition={"x": 25000, "y": 9000})]
    )
    assert any(i["code"] == "R3" for i in issues)
    assert not any(i["code"] == "R4" for i in issues)
    assert any("映射到 C" in i["detail"] for i in issues)


def test_map_location_pair_must_be_reachable() -> None:
    from app.application.plant_model.reachability import analyze_map

    m = model()
    m["locations"] = [
        {"name": "L-A", "links": [{"pointName": "A"}]},
        {"name": "L-C", "links": [{"pointName": "C"}]},
    ]
    issues = analyze_map(m)
    assert any(i["code"] == "M2" for i in issues)
    assert any("L-A" in i["detail"] or "L-C" in i["detail"] for i in issues)


def test_map_location_link_must_have_exit() -> None:
    from app.application.plant_model.reachability import analyze_map

    m = model()
    m["locations"] = [{"name": "L", "links": [{"pointName": "C"}]}]
    issues = analyze_map(m)
    assert any(i["code"] == "M1" for i in issues)


def test_route_issues_carry_params_for_translation() -> None:
    from app.application.plant_model.reachability import analyze_map

    issues = analyze_map(
        {
            "points": [{"name": "A"}, {"name": "B"}],
            "paths": [{"name": "A--B", "srcPointName": "A", "destPointName": "B"}],
            "locations": [{"name": "L-B", "links": [{"pointName": "B"}]}],
        }
    )
    m1 = next(i for i in issues if i["code"] == "M1")
    assert m1["params"] == {"location": "L-B", "point": "B"}


def test_locked_and_zero_speed_directions_never_supply_a_route():
    from app.application.plant_model.reachability import analyze_map

    m = model(reverse=True)
    m["locations"] = [
        {"name": "L-A", "links": [{"pointName": "A"}]},
        {"name": "L-B", "links": [{"pointName": "B"}]},
    ]
    assert not [i for i in analyze_map(m) if i["severity"] == "error"]
    m["paths"][0]["locked"] = True
    assert len([i for i in analyze_map(m) if i["code"] == "M2"]) == 2
    m["paths"][0].update(locked=False, maxVelocity=0)
    assert [i["params"]["location"] for i in analyze_map(m) if i["code"] == "M2"] == ["L-A"]
    assert any(i["code"] == "R4" for i in analyze_routes(m, [vehicle()]))
