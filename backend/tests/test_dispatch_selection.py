"""Server-side auto vehicle selection: never hand an invalid vehicle to the kernel."""

from __future__ import annotations

from tests.fakes import minimal_payload
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


async def _login(client) -> dict:
    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_auto_rejects_vehicle_outside_map(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    kernel.model = minimal_payload()
    kernel.vehicles = [
        {
            "name": "V1",
            "currentPosition": "A",
            "integrationLevel": "TO_BE_UTILIZED", "paused": False, "state": "IDLE",
            "precisePosition": {"x": 999999, "y": 999999, "z": 0},
        }
    ]
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 409, r.text
    assert "没有可执行的车辆" in r.text
    assert not kernel.orders


async def test_auto_sets_intended_vehicle_on_valid_candidate(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    kernel.model = minimal_payload()
    kernel.vehicles = [
        {
            "name": "V1",
            "currentPosition": "A",
            "integrationLevel": "TO_BE_UTILIZED", "paused": False, "state": "IDLE",
            "precisePosition": {"x": 0, "y": 0, "z": 0},
        }
    ]
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    created = next(iter(kernel.orders.values()))
    assert created["payload"]["intendedVehicle"] == "V1"


async def _two_usable_vehicles(kernel) -> None:
    kernel.model = minimal_payload()
    kernel.vehicles = [
        {
            "name": "V1",
            "currentPosition": "A",
            "integrationLevel": "TO_BE_UTILIZED", "paused": False, "state": "IDLE",
            "precisePosition": {"x": 0, "y": 0, "z": 0},
        },
        {
            "name": "V2",
            "currentPosition": "B",
            "integrationLevel": "TO_BE_UTILIZED", "paused": False, "state": "IDLE",
            "precisePosition": {"x": 1000, "y": 0, "z": 0},
        },
    ]


async def test_auto_prefers_idle_over_busy(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    await _two_usable_vehicles(kernel)
    kernel.orders["O1"] = {"name": "O1", "state": "BEING_PROCESSED"}
    kernel.vehicles[0]["transportOrder"] = "O1"
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    order = r.json()["name"]
    assert kernel.orders[order]["payload"]["intendedVehicle"] == "V2"


async def test_auto_treats_park_order_as_available(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    await _two_usable_vehicles(kernel)
    kernel.orders["P1"] = {"name": "Park-abc", "state": "BEING_PROCESSED"}
    kernel.vehicles[0]["transportOrder"] = "Park-abc"
    kernel.orders["O1"] = {"name": "O1", "state": "BEING_PROCESSED"}
    kernel.vehicles[1]["transportOrder"] = "O1"
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    order = r.json()["name"]
    # 停车单随时被替换，V1 视为可立即接手，优先于忙碌的 V2
    assert kernel.orders[order]["payload"]["intendedVehicle"] == "V1"


async def test_auto_deprioritizes_charging(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    await _two_usable_vehicles(kernel)
    kernel.vehicles[0]["state"] = "CHARGING"
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    order = r.json()["name"]
    assert kernel.orders[order]["payload"]["intendedVehicle"] == "V2"


async def test_auto_avoids_contested_paths(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    await _two_usable_vehicles(kernel)
    # V1 的路线要占用 path-0，而 V3 正在移动并持有 path-0
    kernel.route_step_paths = {"V1": ["path-0"], "V2": ["path-1"]}
    kernel.vehicles.append(
        {
            "name": "V3",
            "currentPosition": "A",
            "integrationLevel": "TO_BE_UTILIZED", "paused": False, "state": "IDLE",
            "procState": "PROCESSING_ORDER",
            "claimedResources": ["path-0"],
        }
    )
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    order = r.json()["name"]
    assert kernel.orders[order]["payload"]["intendedVehicle"] == "V2"


async def test_auto_busy_picks_soonest_free(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    await _two_usable_vehicles(kernel)
    # 两车都忙：V1 的当前订单还有一程（剩余成本 1000），V2 的订单已收尾
    kernel.orders["O1"] = {
        "name": "O1",
        "state": "BEING_PROCESSED",
        "driveOrders": [{"state": "TRAVELLING", "destination": {"pointName": "A"}}],
    }
    kernel.orders["O2"] = {
        "name": "O2",
        "state": "BEING_PROCESSED",
        "driveOrders": [{"state": "FINISHED", "destination": {"pointName": "A"}}],
    }
    kernel.vehicles[0]["transportOrder"] = "O1"
    kernel.vehicles[1]["transportOrder"] = "O2"
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    order = r.json()["name"]
    assert kernel.orders[order]["payload"]["intendedVehicle"] == "V2"


async def test_auto_treats_recharge_order_as_available(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    await _two_usable_vehicles(kernel)
    # 内核充电单名是 Recharge-（不是 Charge-），必须同样视为“可立即接手”
    kernel.orders["R1"] = {"name": "Recharge-abc", "state": "BEING_PROCESSED"}
    kernel.vehicles[0]["transportOrder"] = "Recharge-abc"
    kernel.orders["O1"] = {"name": "O1", "state": "BEING_PROCESSED"}
    kernel.vehicles[1]["transportOrder"] = "O1"
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    order = r.json()["name"]
    assert kernel.orders[order]["payload"]["intendedVehicle"] == "V1"
