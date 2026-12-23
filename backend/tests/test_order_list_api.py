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
    assert r.status_code == 422
    detail = (await client.get("/api/orders/T-LOST/detail", headers=headers)).json()
    assert detail["replay_allowed"] and detail["can_recover"]
    r = await client.post("/api/orders/reconcile/discard", headers=headers, json={
        "orders": ["T-LOST"], "action": "discard", "reason": "现场确认未取货",
        "recovery_tokens": {"T-LOST": detail["recovery_token"]},
    })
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


async def test_search_and_active_filter_before_pagination(api, db) -> None:  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from app.adapters.persistence.models import OrderLedger, Site

    client, kernel = api
    _, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
        site_id = await session.scalar(select(Site.id))
        now = datetime.now(UTC)
        for i in range(15):
            session.add(OrderLedger(
                site_id=site_id, kernel_name=f"T-{i}", kind="transport",
                created_at=now - timedelta(minutes=i), state="CREATED",
                payload={
                    "destinations": [
                        {"locationName": "L0", "operation": "not-searchable"},
                        {"locationName": f"Dock-{i}%"},
                    ],
                    "intendedVehicle": f"AGV-{i}",
                },
            ))
        await session.commit()
    kernel.orders["T-14"] = {"name": "T-14", "state": "ACTIVE", "processingVehicle": "Live"}
    headers = await _login(client)
    for params in (
        {"q": "dock-14%"}, {"q": "agv-14"}, {"q": "Live"}, {"q": "t-14"}, {"status": "active"}
    ):
        r = await client.get("/orders/list", params={**params, "limit": 1}, headers=headers)
        assert [o["name"] for o in r.json()["items"]] == ["T-14"]
        assert not r.json()["more"]
    r = await client.get("/orders/list", params={"q": "not-searchable"}, headers=headers)
    assert r.json()["items"] == []


async def test_same_time_cursor_includes_kernel_orders_on_later_pages(api, db) -> None:  # noqa: F811
    from datetime import UTC, datetime

    from sqlalchemy import select

    from app.adapters.persistence.models import OrderLedger, Site

    client, kernel = api
    _, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
        site_id = await session.scalar(select(Site.id))
        now = datetime.now(UTC)
        for name in ("Order-A", "Order-C"):
            session.add(OrderLedger(
                site_id=site_id, kernel_name=name, kind="transport",
                created_at=now, state="FINISHED", payload={},
            ))
        await session.commit()
    kernel.orders["Order-B"] = {
        "name": "Order-B", "creationTime": now.isoformat(), "state": "FINISHED"
    }
    headers = await _login(client)
    params = {"limit": 1}
    for name in ("Order-C", "Order-B", "Order-A"):
        r = await client.get("/orders/list", params=params, headers=headers)
        row = r.json()["items"][0]
        assert row["name"] == name and r.json()["more"] == (name != "Order-A")
        params.update(before=row["created_at"], before_name=name)


async def test_monitor_and_reconcile_read_only_relevant_states(api, db) -> None:  # noqa: F811
    from sqlalchemy import event, select

    from app.adapters.persistence.models import OrderLedger, Site

    client, kernel = api
    engine, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
        site_id = await session.scalar(select(Site.id))
        states = {
            "Lost": "CREATED", "Waiting": "RECONCILING", "Live": "DISPATCHED",
            "Done": "FINISHED", "Cancelled": "WITHDRAWN", "Old": "FINISHED",
        }
        for name, state in states.items():
            session.add(OrderLedger(
                site_id=site_id, kernel_name=name, state=state, kind="transport",
                payload={"destinations": [{"locationName": "L1"}]},
            ))
        await session.commit()
    kernel.orders = {
        "Live": {"name": "Live", "state": "BEING_PROCESSED"},
        "Done": {"name": "Done", "state": "BEING_PROCESSED"},
        "Cancelled": {"name": "Cancelled", "state": "FAILED"},
    }
    headers = await _login(client)
    queries = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture_query(_conn, _cursor, statement, _params, _context, _many):
        if "FROM order_ledger" in statement:
            queries.append(statement)

    snapshot = (await client.get("/orders", headers=headers)).json()
    assert snapshot["ledger_states"] == {k: v for k, v in states.items() if k != "Old"}
    assert {row["name"] for row in snapshot["ledger_open"]} == {"Lost", "Waiting", "Live"}
    reconcile = (await client.post("/orders/reconcile", headers=headers)).json()
    assert reconcile["ledger_count"] == 6
    assert {d["order"]: d["action"] for d in reconcile["diffs"]} == {
        "Lost": "verify", "Waiting": "verify", "Done": "verify",
    }
    assert queries and all("order_ledger.payload" not in query for query in queries)
    # 完整历史仍可按需检索。
    history = (await client.get("/orders/list?q=Old", headers=headers)).json()
    assert [row["name"] for row in history["items"]] == ["Old"]


async def test_large_kernel_snapshot_uses_bounded_parameter_count(api, db) -> None:  # noqa: F811
    from sqlalchemy import event, select

    from app.adapters.persistence.models import OrderLedger, Site

    client, kernel = api
    engine, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
        site_id = await session.scalar(select(Site.id))
        session.add(OrderLedger(
            site_id=site_id, kernel_name="T-1000", state="FINISHED", kind="transport", payload={}
        ))
        await session.commit()
    kernel.orders = {
        f"T-{i}": {
            "name": f"T-{i}", "state": "BEING_PROCESSED", "processingVehicle": "V1",
        }
        for i in range(1001)
    }
    headers = await _login(client)
    sizes = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture_size(_conn, _cursor, statement, params, _context, _many):
        if "FROM order_ledger" in statement:
            sizes.append(len(params))

    snapshot = (await client.get("/orders", headers=headers)).json()
    assert snapshot["ledger_states"] == {"T-1000": "FINISHED"}
    page = (await client.get("/orders/list?status=active&q=v1&limit=3", headers=headers)).json()
    assert page["more"] and len(page["items"]) == 3
    assert page["counts"]["active"] == 1000 and page["counts"]["finished"] == 1
    assert sizes and max(sizes) < 999
