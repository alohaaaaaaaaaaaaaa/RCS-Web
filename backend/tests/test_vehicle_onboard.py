"""车辆接入：Broker 上发现的车 → 登记进内核模型，地图和已有车辆保持不变。"""

from __future__ import annotations

from app.application.fleet.discovery import VdaDiscovery, set_discovery
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401  (fixture 复用)

VDA = "org.opentcs.commadapter.vehicle.vda5050.CommAdapterFactoryImpl"


async def _login(client) -> dict:
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _model() -> dict:
    return {
        "name": "Plant",
        "points": [{"name": "A"}, {"name": "B"}],
        "paths": [],
        "vehicles": [
            {
                "name": "V1",
                "maxVelocity": 800,
                "envelopeKey": "env",
                "properties": [
                    {"name": "tcs:preferredAdapterClass", "value": VDA},
                    {"name": "vda5050:manufacturer", "value": "acme"},
                    {"name": "vda5050:serialNumber", "value": "1"},
                    {"name": "vda5050:deviationXY", "value": "0.5"},
                ],
            }
        ],
    }


def _discovery() -> VdaDiscovery:
    d = VdaDiscovery("localhost", 1883)
    d.connected = True
    d.record("uagv", "v2", "acme", "1", "state", {"version": "2.0.0", "lastNodeId": "A"})
    d.record("uagv", "v2", "acme", "2", "connection", {"connectionState": "ONLINE"})
    d.record(
        "uagv", "v2", "acme", "2", "state",
        {"version": "2.0.0", "lastNodeId": "B", "agvPosition": {"x": 1, "y": 2, "mapId": "hall"}},
    )
    return d


async def test_discovered_marks_pending_and_registered(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    set_discovery(_discovery())
    try:
        r = await client.get("/api/integration/vda5050/discovered", headers=headers)
    finally:
        set_discovery(None)
    assert r.status_code == 200, r.text
    rows = {v["serial_number"]: v for v in r.json()["vehicles"]}
    assert rows["1"]["registered_as"] == "V1"
    assert rows["2"]["registered_as"] is None
    assert rows["2"]["node_known"] is True
    assert rows["2"]["map_id"] == "hall"


async def test_onboard_adds_vehicle_and_keeps_others(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    kernel.vehicles = [{"name": "V1", "integrationLevel": "TO_BE_UTILIZED"}]
    set_discovery(_discovery())
    try:
        r = await client.post(
            "/api/integration/vda5050/onboard",
            headers=headers,
            json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2", "version": "2.0"},
        )
    finally:
        set_discovery(None)
    assert r.status_code == 200, r.text
    names = [v["name"] for v in kernel.model["vehicles"]]
    assert names == ["V1", "AGV-02"]
    new = kernel.model["vehicles"][1]
    props = {p["name"]: p["value"] for p in new["properties"]}
    assert props["vda5050:serialNumber"] == "2"
    assert props["vda5050:mapId"] == "hall"  # 车自己上报的地图
    assert props["vda5050:deviationXY"] == "0.5"  # 调校参数沿用同类车
    assert new["maxVelocity"] == 800
    assert kernel.model["points"] == _model()["points"]
    assert ("V1", "TO_BE_UTILIZED") in kernel.integration_levels
    assert ("AGV-02", "TO_BE_UTILIZED") in kernel.integration_levels


async def test_onboard_rejects_duplicates(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    url = "/api/integration/vda5050/onboard"
    set_discovery(_discovery())

    async def post(name: str, serial: str):
        body = {"name": name, "manufacturer": "acme", "serial_number": serial}
        return await client.post(url, headers=headers, json=body)

    try:
        r = await post("X", "1")
        assert "V1" in r.json()["detail"]
        assert (await post("V1", "9")).status_code == 409
        assert (await post("bad name", "9")).status_code == 409
    finally:
        set_discovery(None)
    assert kernel.puts == []


async def test_onboard_restores_model_when_put_fails(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    kernel.fail_puts = 1
    r = await client.post(
        "/api/integration/vda5050/onboard",
        headers=headers,
        json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
    )
    assert r.status_code == 409, r.text
    assert [v["name"] for v in kernel.model["vehicles"]] == ["V1"]


async def test_onboard_does_not_wait_for_auto_park_orders(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    kernel.orders["Park-1"] = {"name": "Park-1", "state": "BEING_PROCESSED", "type": "Park"}
    set_discovery(_discovery())
    try:
        r = await client.post(
        "/api/integration/vda5050/onboard",
        headers=headers,
        json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
    )
    finally:
        set_discovery(None)
    assert r.status_code == 200, r.text


async def test_remove_and_test_drive(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    model = _model()
    model["paths"] = [
        {"name": "A-B", "srcPointName": "A", "destPointName": "B"},
    ]
    kernel.model = model
    kernel.vehicles = [
        {"name": "V1", "currentPosition": "A", "integrationLevel": "TO_BE_UTILIZED"}
    ]
    r = await client.post("/api/integration/vda5050/vehicles/V1/test-drive", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["to"] == "B"
    order = kernel.orders[r.json()["order"]]
    assert order["payload"]["intendedVehicle"] == "V1"

    kernel.vehicles[0]["transportOrder"] = r.json()["order"]
    r = await client.delete("/api/integration/vda5050/vehicles/V1", headers=headers)
    assert r.status_code == 409  # 有任务时拒绝

    kernel.vehicles[0]["transportOrder"] = None
    r = await client.delete("/api/integration/vda5050/vehicles/V1", headers=headers)
    assert r.status_code == 200, r.text
    assert kernel.model["vehicles"] == []


async def test_route_query_maps_locations_to_points(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    model = _model()
    model["locations"] = [{"name": "Dock", "links": [{"pointName": "B"}]}]
    kernel.model = model
    r = await client.post(
        "/api/vehicles/V1/routes",
        headers=headers,
        json={"destinations": ["Dock", "A"], "source": "A"},
    )
    assert r.status_code == 200, r.text
    routes = r.json()["routes"]
    assert [x["destination"] for x in routes] == ["Dock", "A"]
    assert routes[0]["point"] == "B"
    assert kernel.route_queries == [("V1", ["B", "A"], "A")]


async def test_onboard_rejects_unseen_vehicle(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    kernel.model = _model()
    set_discovery(None)
    try:
        r = await client.post(
            "/api/integration/vda5050/onboard",
            headers=headers,
            json={"name": "AGV-02", "manufacturer": "acme", "serial_number": "2"},
        )
    finally:
        set_discovery(None)
    assert r.status_code == 409, r.text
    assert "未在 Broker 上出现" in r.json()["detail"]
    assert kernel.puts == []
