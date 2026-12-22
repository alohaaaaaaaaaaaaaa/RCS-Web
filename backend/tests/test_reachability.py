"""Directed route sanity for publishing and runtime status."""

from __future__ import annotations

from app.application.plant_model.precheck import compile_model
from app.application.plant_model.reachability import (
    analyze_map,
    analyze_routes,
    publish_route_issues,
)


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
    m = model()
    m["locations"] = [
        {"name": "L-A", "links": [{"pointName": "A"}]},
        {"name": "L-C", "links": [{"pointName": "C"}]},
    ]
    issues = analyze_map(m)
    assert any(i["code"] == "M2" for i in issues)
    assert any("L-A" in i["detail"] or "L-C" in i["detail"] for i in issues)


def test_map_location_link_must_have_exit() -> None:
    m = model()
    m["locations"] = [{"name": "L", "links": [{"pointName": "C"}]}]
    issues = analyze_map(m)
    assert any(i["code"] == "M1" for i in issues)


def test_route_issues_carry_params_for_translation() -> None:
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


def _path(start: str, end: str, *, locked: bool = False, reverse: int = 500) -> dict:
    return {
        "name": f"{start}-{end}",
        "srcPointName": start,
        "destPointName": end,
        "maxVelocity": 500,
        "maxReverseVelocity": reverse,
        "locked": locked,
    }


def _location(point: str) -> dict:
    return {"name": f"L-{point}", "links": [{"pointName": point}]}


def test_distinguish_isolated_locked_invalid_and_one_way_points() -> None:
    m = {
        "points": [{"name": p} for p in "ABCDEF"],
        "paths": [
            _path("A", "B", reverse=0),
            _path("C", "D", locked=True),
            {**_path("F", "A", reverse=0), "maxVelocity": 0},
        ],
    }
    issues = publish_route_issues(m)
    assert [(i["code"], i["params"]["point"]) for i in issues] == [
        ("M3", "B"), ("M5", "C"), ("M5", "D"), ("M4", "E"), ("M6", "F"),
    ]
    assert all(i["severity"] == "warning" for i in issues)
    assert issues[1]["params"]["paths"] == ["C-D"]

    m["locations"] = [_location("C"), _location("E")]
    m["paths"].append(_path("E", "E"))
    blocked = [i for i in publish_route_issues(m) if i["severity"] == "error"]
    assert [i["code"] for i in blocked] == ["M1", "M1"]
    assert blocked[0]["params"]["paths"] == ["C-D"]


def test_independent_work_areas_and_one_way_transfer_have_different_severity() -> None:
    m = {
        "points": [{"name": p} for p in "ABCD"],
        "paths": [_path("A", "B"), _path("C", "D")],
        "locations": [_location("A"), _location("D")],
    }
    separate = publish_route_issues(m)
    assert len(separate) == 1
    assert separate[0]["code"] == "P9"
    assert separate[0]["severity"] == "warning"
    assert separate[0]["params"] == {"n": 2, "locations": ["L-A", "L-D"]}
    m["paths"].append(_path("B", "C", reverse=0))
    directed = publish_route_issues(m)
    assert len(directed) == 1
    assert directed[0]["code"] == "M9"
    assert directed[0]["severity"] == "error"
    assert directed[0]["details"] == [{"location": "L-D", "others": ["L-A"]}]


def test_only_proven_lock_groups_repeated_failures_and_keeps_details() -> None:
    m = {
        "points": [{"name": p} for p in "ABCDE"],
        "paths": [
            _path("A", "B"), _path("B", "C", locked=True), _path("C", "D"),
            _path("A", "E", locked=True),  # This lock cannot restore any missing route.
        ],
        "locations": [_location(p) for p in "ABCD"],
    }
    assert len([i for i in analyze_map(m) if i["code"] == "M2"]) == 4
    issues = publish_route_issues(m)
    assert [i["code"] for i in issues] == ["M5", "M7"]
    lock = issues[1]
    assert lock["severity"] == "warning"
    assert lock["params"] == {"path": "B-C", "n": 4, "targets": 4}
    assert lock["details"][0] == {"location": "L-A", "others": ["L-C", "L-D"]}
    assert lock["details"][-1] == {"location": "L-D", "others": ["L-A", "L-B"]}
    m["paths"][1]["locked"] = False
    assert [i["code"] for i in publish_route_issues(m)] == ["M5"]


def test_locked_two_way_paths_report_editor_names_and_distinct_locations() -> None:
    m = compile_model({
        "points": [{"name": p} for p in "ABCDE"],
        "paths": [
            _path("A", "B"), _path("C", "D"),
            {**_path("B", "C", locked=True, reverse=0), "returnPathName": "C-B"},
            {**_path("E", "A", locked=True, reverse=0), "returnPathName": "A-E"},
        ],
        "locations": [_location(p) for p in "ABCD"],
    })
    m["paths"].reverse()
    issues = publish_route_issues(m)
    assert [i["code"] for i in issues] == ["M5", "M7"]
    assert issues[0]["params"] == {"point": "E", "paths": ["E-A"]}
    assert issues[1]["params"] == {"path": "B-C", "n": 4, "targets": 4}
    assert issues[1]["details"] == [
        {"location": f"L-{p}", "others": ["L-C", "L-D"] if p in "AB" else ["L-A", "L-B"]}
        for p in "ABCD"
    ]

    # 相同端点但独立绘制的反向路径仍各自是一个解锁操作。
    for path in m["paths"]:
        path["properties"] = []
    issues = publish_route_issues(m)
    assert [i["code"] for i in issues] == ["M5", "M7", "M7"]
    assert issues[0]["params"]["paths"] == ["A-E", "E-A"]
    assert [i["params"] for i in issues[1:]] == [
        {"path": "B-C", "n": 2, "targets": 2},
        {"path": "C-B", "n": 2, "targets": 2},
    ]


def test_locked_return_at_location_reports_drawn_path_in_both_checks() -> None:
    m = compile_model({
        "points": [{"name": p} for p in "AB"],
        "paths": [{**_path("A", "B", locked=True, reverse=0), "returnPathName": "B-A"}],
        "locations": [_location("B")],
    })
    for check in (publish_route_issues, analyze_map):
        issues = check(m)
        assert [i["code"] for i in issues] == ["M1", "M5"]
        assert [i["params"]["paths"] for i in issues] == [["A-B"], ["A-B"]]


def test_multiple_or_ambiguous_lock_causes_do_not_blame_a_single_path() -> None:
    m = {
        "points": [{"name": p} for p in "ABCDE"],
        "paths": [
            _path("A", "B"), _path("B", "C", locked=True),
            _path("C", "D", locked=True), _path("D", "E"),
        ],
        "locations": [_location("A"), _location("E")],
    }
    assert [i["code"] for i in publish_route_issues(m)] == ["M5", "M8"]
    m["paths"].extend([_path("A", "E", locked=True), _path("B", "D", locked=True)])
    assert [i["code"] for i in publish_route_issues(m)] == ["M5", "M8"]
    m["paths"][1]["maxReverseVelocity"] = 0
    m["paths"] = m["paths"][:4]
    # Unlocking all paths would restore only the forward transfer.
    issues = publish_route_issues(m)
    assert [i["code"] for i in issues] == ["M5", "M8", "M9"]
    assert issues[-1]["details"] == [{"location": "L-E", "others": ["L-A"]}]


def test_connected_area_fast_check_preserves_point_issues_and_checks_return_routes() -> None:
    m = {
        "points": [{"name": p} for p in "ABCDE"],
        "paths": [_path(a, b, reverse=0) for a, b in ("AB", "BC", "CD", "DA")],
        "locations": [_location(p) for p in "ABC"],
    }
    # A directed ring has no bidirectional path, yet all stops can reach each other.
    assert publish_route_issues(m) == analyze_map(m)
    assert [i["code"] for i in publish_route_issues(m)] == ["M4"]
    m["paths"][-1]["locked"] = True
    # A still reaches every stop, but B and C can no longer return to A.
    issues = publish_route_issues(m)
    assert [i["code"] for i in issues] == ["M3", "M4", "M7"]
    assert issues[-1]["params"] == {"path": "D-A", "n": 2, "targets": 2}
