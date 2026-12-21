"""订单下发与重放在超时、明确拒绝、幂等重试等情况下的契约。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest_asyncio
from sqlalchemy import func, select

from app.adapters.kernel_client.http import KernelApiError
from app.adapters.persistence.models import AuditLog, OrderLedger
from app.application.orders.service import OrderLedgerService
from app.core.model_lock import plant_model_write_lock
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401

DESTS = [{"locationName": "L1", "operation": "NOP"}]
BODY = {"name": "T-1", "idempotency_key": "req-1", "destinations": DESTS}


@pytest_asyncio.fixture
async def orders(api, db):  # noqa: F811
    client, kernel = api
    _, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
    r = await client.post("/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    return client, kernel, sessions


async def test_dispatch_failure_does_not_fail_accepted_order(orders):
    client, kernel, sessions = orders
    kernel.trigger_dispatcher = AsyncMock(side_effect=TimeoutError())
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 200
    assert r.json()["state"] == "CREATED" and r.json()["dispatch_pending"]
    assert (await client.post("/orders/reconcile")).json()["diffs"] == []
    async with sessions() as session:
        row = await session.scalar(select(OrderLedger))
        await OrderLedgerService(session).sync_state(row.id, "FINISHED")
    kernel.orders.clear()
    retry = await client.post("/orders", json=BODY)
    assert retry.json()["state"] == "FINISHED"
    assert retry.json()["reused"] and not kernel.orders


async def test_lost_create_response_recovered_by_name(orders):
    client, kernel, _ = orders

    async def post(name, payload):
        kernel.orders[name] = {"name": name, "state": "BEING_PROCESSED"}
        raise TimeoutError()

    kernel.create_transport_order = AsyncMock(side_effect=post)
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "DISPATCHED"
    kernel.vehicles.clear()
    retry = await client.post("/orders", json={**BODY, "name": "other-name"})
    assert retry.json()["reused"] and retry.json()["name"] == "T-1"
    kernel.create_transport_order.assert_awaited_once()


async def test_unknown_submission_not_replayed_or_discarded(orders):
    client, kernel, _ = orders
    kernel.create_transport_order = AsyncMock(side_effect=TimeoutError())
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 502 and r.headers["X-Order-State"] == "RECONCILING"
    retry = await client.post("/orders", json=BODY)
    assert retry.status_code == 409 and retry.headers["X-Order-State"] == "RECONCILING"
    assert (await client.get("/orders/list")).json()["items"][0]["state"] == "RECONCILING"
    assert (await client.post("/orders/reconcile")).json()["diffs"][0]["action"] == "verify"
    assert (await client.post("/orders/reconcile/apply")).json()["count"] == 0
    assert (await client.post("/orders/reconcile/discard")).json()["closed"] == []
    kernel.orders["T-1"] = {"name": "T-1", "state": "FINISHED"}
    confirmed = await client.post("/orders", json=BODY)
    assert confirmed.json()["state"] == "FINISHED"
    kernel.create_transport_order.assert_awaited_once()


async def test_rejected_submission_stays_rejected_on_retry(orders):
    client, kernel, sessions = orders
    kernel.create_transport_order = AsyncMock(
        side_effect=KernelApiError("POST", "/transportOrders/T-1", 400, "invalid")
    )
    for status in (502, 409):
        r = await client.post("/orders", json=BODY)
        assert r.status_code == status and r.headers["X-Order-State"] == "FAILED"

    batch = {"batch_key": "b", "orders": [{"destinations": DESTS}]}
    for reused in (False, True):
        result = (await client.post("/orders/batch", json=batch)).json()
        assert result["ok_count"] == 0
        item = result["results"][0]
        assert item["reused"] is reused and not item["ok"] and item["state"] == "FAILED"
    assert kernel.create_transport_order.await_count == 2
    assert kernel.triggered == 0
    async with sessions() as session:
        assert await session.scalar(
            select(func.count()).select_from(AuditLog).where(
                AuditLog.action == "order.created", AuditLog.ok.is_(False)
            )
        ) == 2


async def test_same_name_different_key_conflict_has_no_duplicate_audit(orders):
    client, _, sessions = orders
    assert (await client.post("/orders", json=BODY)).status_code == 200
    r = await client.post("/orders", json={**BODY, "idempotency_key": "other-key"})
    assert r.status_code == 409
    async with sessions() as session:
        assert await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "order.created")
        ) == 1


async def test_replay_reports_only_success_and_keeps_uncertain_order(orders):
    client, kernel, _ = orders
    for name in ("T-A", "T-B", "T-C"):
        await client.post("/orders", json={"name": name, "destinations": DESTS})
    kernel.orders.clear()
    original = kernel.create_transport_order

    async def replay(name, payload):
        if name == "T-A":
            raise TimeoutError()
        return await original(name, payload)

    kernel.create_transport_order = AsyncMock(side_effect=replay)
    kernel.trigger_dispatcher = AsyncMock(side_effect=TimeoutError())
    r = await client.post("/orders/reconcile/apply", json={"orders": []})
    assert r.json()["count"] == 0
    r = await client.post("/orders/reconcile/apply", json={"orders": ["T-A", "T-B"]})
    body = r.json()
    assert body["count"] == body["replayed_count"] == body["failed_count"] == 1
    assert body["dispatch_pending"]
    r = await client.post("/orders/reconcile/discard", json={"orders": ["T-A"]})
    assert r.json()["closed"] == []
    r = await client.post("/orders/reconcile/discard", json={"orders": ["T-C"]})
    assert r.json()["closed"] == ["T-C"]
    assert (await client.post("/orders/reconcile/apply")).json()["replayed_count"] == 0
    assert kernel.create_transport_order.await_count == 2


async def test_model_write_prevents_new_orders_and_replay(orders):
    client, kernel, sessions = orders
    assert (await client.post("/orders", json=BODY)).status_code == 200
    kernel.orders.clear()
    async with sessions() as session, plant_model_write_lock(session):
        for endpoint, data in (
            ("/orders", {"destinations": DESTS}),
            ("/orders/batch", {"orders": [{"destinations": DESTS}]}),
            ("/orders/reconcile/apply", {"orders": ["T-1"]}),
        ):
            r = await client.post(endpoint, json=data)
            assert r.status_code == 409, r.text
    assert not kernel.orders


async def test_concurrent_idempotency_conflict_reuses_winner_without_new_audit(orders, monkeypatch):
    """模拟 SELECT 查重后竞争者先提交，后来的 INSERT 应复用赢家且不重复写审计。"""
    client, kernel, sessions = orders
    assert (await client.post("/orders", json=BODY)).status_code == 200
    async with sessions() as session:
        svc = OrderLedgerService(session, kernel)
        winner = await session.scalar(select(OrderLedger))
        monkeypatch.setattr(svc, "find_by_idempotency", AsyncMock(side_effect=[None, winner]))
        row, reused, error = await svc.submit(
            winner.site_id, "T-other", winner.payload, winner.created_by, BODY["idempotency_key"]
        )
        assert reused and error is None and row.id == winner.id
        assert await session.scalar(select(func.count()).select_from(OrderLedger)) == 1
        assert await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "order.created")
        ) == 1
    assert list(kernel.orders) == ["T-1"]


async def test_replay_skips_if_kernel_cannot_confirm_missing(orders):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    kernel.orders.clear()
    kernel.get_transport_order = AsyncMock(side_effect=TimeoutError())
    r = await client.post("/orders/reconcile/apply", json={"orders": ["T-1"]})
    assert r.json()["failed_count"] == 1
    assert r.json()["replayed_count"] == r.json()["count"] == 0
    assert not kernel.orders


async def test_completed_during_submit_survives_late_rejection(orders):
    client, kernel, sessions = orders

    async def rejected(name, _payload):
        async with sessions() as other:
            ledger = await other.scalar(select(OrderLedger))
            await OrderLedgerService(other).sync_state(ledger.id, "FINISHED")
        raise KernelApiError("POST", name, 400, "late error")

    kernel.create_transport_order = rejected
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 200 and r.json()["state"] == "FINISHED"
    assert not kernel.triggered
