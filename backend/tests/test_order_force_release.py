"""撤单的强制释放：订单已是终态但仍挂在车上时，immediate=true 让内核直接释放车辆。"""

from __future__ import annotations

from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401  (fixture 复用)


async def _login(client) -> dict:
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_force_release_stuck_withdrawn_order(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    kernel.orders["T1"] = {"name": "T1", "state": "WITHDRAWN", "processingVehicle": "V1"}
    kernel.vehicles = [{"name": "V1", "transportOrder": "T1", "paused": True, "state": "IDLE"}]

    # 普通撤单仍然拒绝终态订单
    r = await client.post("/api/orders/T1/withdraw", headers=headers)
    assert r.status_code == 409, r.text

    r = await client.post("/api/orders/T1/withdraw?immediate=true", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["released"] == "V1"
    assert kernel.force_released == ["T1"]
    assert kernel.vehicles[0]["transportOrder"] is None


async def test_force_release_refused_when_not_on_vehicle(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    kernel.orders["T2"] = {"name": "T2", "state": "FINISHED", "processingVehicle": "V1"}
    kernel.vehicles = [{"name": "V1", "transportOrder": None}]

    r = await client.post("/api/orders/T2/withdraw?immediate=true", headers=headers)
    assert r.status_code == 409, r.text
    assert kernel.force_released == []
