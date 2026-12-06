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
            "integrationLevel": "TO_BE_UTILIZED",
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
            "integrationLevel": "TO_BE_UTILIZED",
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
