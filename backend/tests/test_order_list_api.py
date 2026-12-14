"""订单列表 / 详情接口：以账本为准，内核重启后历史仍在。"""

from __future__ import annotations

from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401  (fixture 复用)


async def _login(client) -> dict:
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_order_list_and_detail_survive_kernel_restart(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    body = {
        "name": "T-MULTI",
        "destinations": [
            {"locationName": "L1", "operation": "Load cargo"},
            {"locationName": "L2", "operation": "Unload cargo"},
        ],
    }
    r = await client.post("/api/orders", json=body, headers=headers)
    assert r.status_code == 200, r.text

    # 模拟内核重启：内核里的订单全没了
    kernel.orders.clear()

    r = await client.get("/api/orders/list", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert [i["name"] for i in data["items"]] == ["T-MULTI"]
    item = data["items"][0]
    assert item["destinations"] == [
        {"location": "L1", "operation": "Load cargo"},
        {"location": "L2", "operation": "Unload cargo"},
    ]
    assert item["created_by"] == "admin"
    assert item["kind"] == "manual"
    # 内核重启后账本还开着：标为丢失、没有车、不算进行中
    assert item["state"] == "LOST"
    assert item["vehicle"] is None
    assert data["counts"]["active"] == 0
    r = await client.get("/api/orders/list?status=active", headers=headers)
    assert r.json()["items"] == []

    r = await client.get("/api/orders/list?q=l2", headers=headers)
    assert [i["name"] for i in r.json()["items"]] == ["T-MULTI"]
    r = await client.get("/api/orders/list?status=finished", headers=headers)
    assert r.json()["items"] == []

    r = await client.get("/api/orders/T-MULTI/detail", headers=headers)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["in_kernel"] is False
    assert detail["events"][0]["type"] == "created"

    r = await client.get("/api/orders/NOPE/detail", headers=headers)
    assert r.status_code == 404


async def test_kernel_only_auto_orders_listed_and_not_reconciled(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    kernel.orders["Park-X"] = {
        "name": "Park-X",
        "state": "BEING_PROCESSED",
        "type": "Park",
        "processingVehicle": "V1",
        "creationTime": "2026-12-05T10:00:00Z",
        "driveOrders": [{"destination": {"destination": "P1", "operation": "PARK"}}],
    }
    r = await client.post(
        "/api/orders",
        json={"name": "T-NEW", "destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    r = await client.get("/api/orders/list", headers=headers)
    names = [i["name"] for i in r.json()["items"]]
    assert names.index("T-NEW") < names.index("Park-X")  # 按真实时间倒序：新建的在前
    item = next(i for i in r.json()["items"] if i["name"] == "Park-X")
    assert item["kind"] == "auto" and item["state"] == "DISPATCHED"
    assert item["destinations"] == [{"location": "P1", "operation": "PARK"}]

    r = await client.post("/api/orders/reconcile", headers=headers)
    assert all(d["order"] != "Park-X" for d in r.json()["diffs"])

    r = await client.get("/api/orders/Park-X/detail", headers=headers)
    assert r.status_code == 200 and r.json()["in_kernel"] is True


async def test_discard_orders_lost_by_kernel_restart(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    r = await client.post(
        "/api/orders",
        json={"name": "T-LOST", "destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    kernel.orders.clear()  # 内核重启

    r = await client.post("/api/orders/reconcile/discard", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["closed"] == ["T-LOST"]
    r = await client.get("/api/orders/list?status=withdrawn", headers=headers)
    assert [i["name"] for i in r.json()["items"]] == ["T-LOST"]
    r = await client.post("/api/orders/reconcile", headers=headers)
    assert r.json()["diffs"] == []


async def test_preempted_auto_park_is_cancelled_not_failed(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    kernel.orders["Park-FAILED"] = {
        "name": "Park-FAILED",
        "state": "FAILED",
        "type": "Park",
        "processingVehicle": "V1",
        "creationTime": "2026-12-05T10:00:00Z",
        "driveOrders": [{"destination": {"destination": "P1", "operation": "PARK"}}],
    }

    r = await client.get("/api/orders/list?status=failed", headers=headers)
    assert r.status_code == 200, r.text
    assert all(i["name"] != "Park-FAILED" for i in r.json()["items"])

    r = await client.get("/api/orders/list?status=withdrawn", headers=headers)
    assert r.status_code == 200, r.text
    item = next(i for i in r.json()["items"] if i["name"] == "Park-FAILED")
    assert item["state"] == "WITHDRAWN"
    assert item["kernel_state"] == "FAILED"
    assert item["auto_cancelled"] is True

    r = await client.get("/api/orders/Park-FAILED/detail", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "WITHDRAWN"
    assert r.json()["auto_cancelled"] is True


async def test_list_vehicle_falls_back_to_intended(api, db) -> None:  # noqa: F811
    from sqlalchemy import select

    from app.adapters.persistence.models import OrderLedger, Site
    from app.application.orders.service import OrderLedgerService

    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    # 已完成订单：内核清空了 processingVehicle，账本里仍有 intendedVehicle
    kernel.orders["T-FALLBACK"] = {
        "name": "T-FALLBACK",
        "state": "FINISHED",
        "processingVehicle": None,
        "creationTime": "2026-12-05T10:00:00Z",
    }
    async with Session() as s:
        site = (
            await s.execute(select(Site).where(Site.code == "site-001"))
        ).scalars().one()
        svc = OrderLedgerService(s, kernel)
        await svc.record_order(
            site.id,
            "T-FALLBACK",
            {
                "destinations": [{"locationName": "L1", "operation": "NOP"}],
                "intendedVehicle": "V1",
            },
        )
        ledger = (
            await s.execute(
                select(OrderLedger).where(OrderLedger.kernel_name == "T-FALLBACK")
            )
        ).scalars().one()
        await svc.sync_state(ledger.id, "FINISHED")

    r = await client.get("/api/orders/list", headers=headers)
    assert r.status_code == 200, r.text
    item = next(i for i in r.json()["items"] if i["name"] == "T-FALLBACK")
    assert item["vehicle"] == "V1"
