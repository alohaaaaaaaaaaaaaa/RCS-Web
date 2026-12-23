"""订单下发与重放在超时、明确拒绝、幂等重试等情况下的契约。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.adapters.kernel_client.http import HttpKernelGateway, KernelApiError
from app.adapters.persistence.models import AuditLog, OrderEvent, OrderLedger
from app.application.orders.service import OrderLedgerService
from app.application.orders.sync import handle_order_event
from app.core.model_lock import plant_model_write_lock
from tests.fakes import minimal_payload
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


async def _recovery(client, action="replay", names=("T-1",)):
    tokens = {}
    for name in names:
        detail = await client.get(f"/orders/{name}/detail")
        assert detail.status_code == 200, detail.text
        tokens[name] = detail.json()["recovery_token"]
    return {
        "orders": list(names), "action": action, "reason": "已核对货物及车辆状态",
        "recovery_tokens": tokens,
    }


async def _confirm(client, state, reason):
    detail = (await client.get("/orders/T-1/detail")).json()
    return {"state": state, "reason": reason, "recovery_token": detail["recovery_token"]}


async def test_short_order_numbers_survive_clock_rollback_and_retries(orders, monkeypatch):
    client, kernel, sessions = orders
    ms = 1797823369239
    clock = Mock(return_value=ms)
    monkeypatch.setattr("app.application.orders.service._now_ms", clock)
    kernel.create_transport_order = AsyncMock(wraps=kernel.create_transport_order)
    first = {"destinations": DESTS, "idempotency_key": "first"}
    original = (await client.post("/orders", json=first)).json()
    assert original["name"] == f"TOrder-{ms}"
    assert str(uuid.UUID(original["id"])) == original["id"]

    clock.return_value = ms + 1
    second = (await client.post("/orders", json={"destinations": DESTS})).json()
    assert second["name"] == f"TOrder-{ms + 1}"
    clock.return_value = ms
    third = (await client.post("/orders", json={**first, "idempotency_key": "third"})).json()
    assert third["name"] == f"TOrder-{ms + 2}"

    retry = (await client.post("/orders", json=first)).json()
    assert retry["reused"] and retry["id"] == original["id"] and retry["name"] == original["name"]
    assert kernel.create_transport_order.await_count == 3
    assert list(kernel.orders) == [original["name"], second["name"], third["name"]]
    async with sessions() as session:
        targets = await session.scalars(
            select(AuditLog.target_id).where(AuditLog.action == "order.created")
        )
        assert sorted(targets) == sorted(kernel.orders)


async def test_short_number_is_not_reassigned_after_kernel_timeout(orders, monkeypatch):
    client, kernel, _ = orders
    monkeypatch.setattr("app.application.orders.service._now_ms", lambda: 1797823369239)
    kernel.create_transport_order = AsyncMock(side_effect=TimeoutError())
    body = {"destinations": DESTS, "idempotency_key": "lost-response"}
    first = await client.post("/orders", json=body)
    assert first.status_code == 502 and first.headers["X-Order-State"] == "RECONCILING"
    name = "TOrder-1797823369239"
    assert first.json()["order"] == name
    kernel.orders[name] = {"name": name, "state": "FINISHED"}
    retry = (await client.post("/orders", json=body)).json()
    assert retry["reused"] and retry["name"] == name and retry["state"] == "FINISHED"
    kernel.create_transport_order.assert_awaited_once()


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
        kernel.orders[name] = {
            "name": name, "state": "BEING_PROCESSED", "processingVehicle": "V1",
        }
        raise TimeoutError()

    kernel.create_transport_order = AsyncMock(side_effect=post)
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "DISPATCHED"
    assert r.json()["intendedVehicle"] is None and r.json()["processingVehicle"] == "V1"
    kernel.vehicles.clear()
    retry = await client.post("/orders", json={**BODY, "name": "other-name"})
    assert retry.json()["reused"] and retry.json()["name"] == "T-1"
    kernel.create_transport_order.assert_awaited_once()


@pytest.mark.parametrize(
    "source", ["create", "retry", "snapshot", "detail", "history", "reconcile"]
)
async def test_processing_vehicle_survives_kernel_cleanup(orders, source):
    client, kernel, sessions = orders
    receipt = {"name": "T-1", "state": "BEING_PROCESSED", "processingVehicle": "Truck-42"}
    if source == "create":
        kernel.create_transport_order = AsyncMock(return_value=receipt)
    created = (await client.post("/orders", json=BODY)).json()
    assert created["intendedVehicle"] is None
    assert created["processingVehicle"] == ("Truck-42" if source == "create" else None)
    kernel.orders["T-1"] = receipt
    if source == "retry":
        reused = (await client.post("/orders", json=BODY)).json()
        assert reused["reused"] and reused["processingVehicle"] == "Truck-42"
        assert reused["intendedVehicle"] is None
    elif source == "reconcile":
        assert (await client.post("/orders/reconcile")).status_code == 200
    elif source != "create":
        path = {"snapshot": "", "detail": "/T-1/detail", "history": "/list"}[source]
        assert (await client.get("/orders" + path)).status_code == 200

    async with sessions() as session:
        row = await session.scalar(select(OrderLedger))
        assert row.processing_vehicle == "Truck-42" and row.requested_vehicle == ""
        assert "intendedVehicle" not in row.payload
        await handle_order_event(session, {"name": "T-1", "state": "FINISHED"})
    kernel.orders.clear()
    detail = (await client.get("/orders/T-1/detail")).json()
    assert detail["vehicle"] == "Truck-42" and detail["intended_vehicle"] is None
    matches = (await client.get("/orders/list?q=truck-42")).json()["items"]
    assert [item["name"] for item in matches] == ["T-1"]


@pytest.mark.parametrize("assigned,via_sse", [(None, False), (None, True), ("V1", True)])
async def test_lost_executing_order_needs_manual_evidence_not_replay(orders, assigned, via_sse):
    client, kernel, sessions = orders
    await client.post("/orders", json=BODY)
    receipt = {"name": "T-1", "state": "BEING_PROCESSED", "processingVehicle": assigned}
    if via_sse:
        async with sessions() as session:
            await handle_order_event(session, receipt)
    else:
        kernel.orders["T-1"] = receipt
        assert (await client.get("/orders")).status_code == 200
    kernel.orders.clear()
    vehicle = kernel.vehicles[0]
    kernel.vehicles.append({**vehicle, "name": "V2"})
    vehicle.update(state="EXECUTING", transportOrder="T-1", paused=True, driving=True)
    diff = (await client.post("/orders/reconcile")).json()["diffs"][0]
    assert diff["action"] == "verify" and diff["issue"] == "execution_unconfirmed"
    detail = (await client.get("/orders/T-1/detail")).json()
    assert detail["execution_unconfirmed"] and detail["state"] == "LOST"
    assert detail["vehicle"] == assigned
    confirm = "/orders/T-1/confirm-result"
    for attached in ("T-1", None):
        vehicle["transportOrder"] = attached
        evidence = await _confirm(client, "FINISHED", "已核实货物完成交接")
        assert (await client.post(confirm, json=evidence)).status_code == 409
        discard = await _recovery(client, "discard")
        assert (await client.post("/orders/reconcile/discard", json=discard)).status_code == 409
        replay = await _recovery(client)
        assert not (await client.post("/orders/reconcile/apply", json=replay)).json()[
            "replayed_count"
        ]
        assert not kernel.orders
    vehicle.update(state="IDLE", driving=False)
    evidence = await _confirm(client, "FINISHED", "已核实货物完成交接")
    assert (await client.post(confirm, json=evidence)).json()["state"] == "FINISHED"
    async with sessions() as session:
        audit = await session.scalar(select(AuditLog).where(
            AuditLog.action == "order.result_confirmed"
        ))
        assert audit.before["state"] == ("DISPATCHED" if via_sse else "CREATED")
        assert audit.reason == evidence["reason"]


async def test_unknown_vehicle_does_not_bypass_recovery_checks(orders):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    kernel.orders.clear()
    vehicle = kernel.vehicles[0]
    target = await _recovery(client)
    discard = await _recovery(client, "discard")
    for fleet in (
        [], [{**vehicle, "driving": True}], [{**vehicle, "state": "UNKNOWN"}],
        [{**vehicle, "state": "EXECUTING"}, {**vehicle, "name": "V2"}],
    ):
        kernel.vehicles = fleet
        reply = (await client.post("/orders/reconcile/apply", json=target)).json()
        assert reply["failed_count"] == 1 and not kernel.orders
        assert (await client.post("/orders/reconcile/discard", json=discard)).status_code == 409
    kernel.vehicles = [vehicle]
    assert (await client.post("/orders/reconcile/apply", json=target)).json()["replayed_count"] == 1
    assert "intendedVehicle" not in kernel.orders["T-1"]["payload"]


async def test_pending_withdrawal_uses_actual_vehicle_and_vda_standstill(orders, monkeypatch):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    kernel.orders["T-1"].update(state="BEING_PROCESSED", processingVehicle="V1")
    kernel.withdraw_order = AsyncMock()
    assert (await client.post("/orders/T-1/withdraw")).json()["pending"]
    kernel.orders.clear()
    path = "/orders/T-1/confirm-result"
    body = await _confirm(client, "WITHDRAWN", "已核实任务中止")
    kernel.vehicles[0].update(state="EXECUTING", driving=True)
    assert (await client.post(path, json=body)).status_code == 409
    kernel.vehicles[0].update(state="IDLE", driving=False)
    kernel.model = minimal_payload()
    kernel.model["vehicles"][0]["properties"] = {
        "vda5050:manufacturer": "Maker", "vda5050:serialNumber": "SN",
    }
    discovery = Mock()
    monkeypatch.setattr("app.application.orders.service.get_discovery", lambda: discovery)
    discovery.confirmed_standstill.return_value = "B"
    assert (await client.post(path, json=body)).status_code == 409
    discovery.confirmed_standstill.return_value = "A"
    assert (await client.post(path, json=body)).json()["state"] == "WITHDRAWN"


async def test_unknown_submission_not_replayed_or_discarded(orders):
    client, kernel, _ = orders
    kernel.create_transport_order = AsyncMock(side_effect=TimeoutError())
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 502 and r.headers["X-Order-State"] == "RECONCILING"
    retry = await client.post("/orders", json=BODY)
    assert retry.status_code == 409 and retry.headers["X-Order-State"] == "RECONCILING"
    for response in (r, retry):
        assert response.json() == {
            "detail": response.json()["detail"], "order": BODY["name"],
            "state": "RECONCILING", "code": "ORDER_RESULT_UNKNOWN", "retryable": False,
        }
    assert (await client.get("/orders/list")).json()["items"][0]["state"] == "RECONCILING"
    assert (await client.post("/orders/reconcile")).json()["diffs"][0]["action"] == "verify"
    assert (await client.post("/orders/reconcile/apply")).json()["count"] == 0
    assert (await client.post("/orders/reconcile/discard")).status_code == 422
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
        assert r.json()["code"] == "ORDER_FAILED" and r.json()["retryable"] is False

    batch = {"batch_key": "b", "orders": [{"destinations": DESTS}]}
    for reused in (False, True):
        result = (await client.post("/orders/batch", json=batch)).json()
        assert result["ok_count"] == 0
        item = result["results"][0]
        assert item["reused"] is reused and not item["ok"] and item["state"] == "FAILED"
        assert item["code"] == "ORDER_FAILED" and item["order"] == item["name"]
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
    assert r.json()["code"] == "DUPLICATE_ORDER_NAME" and not r.json()["retryable"]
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
    replay_body = await _recovery(client, names=("T-A", "T-B"))
    r = await client.post("/orders/reconcile/apply", json=replay_body)
    body = r.json()
    assert body["count"] == body["replayed_count"] == body["failed_count"] == 1
    assert body["dispatch_pending"]
    discard = await _recovery(client, "discard", ("T-A",))
    r = await client.post("/orders/reconcile/discard", json=discard)
    assert r.status_code == 409
    discard = await _recovery(client, "discard", ("T-C",))
    r = await client.post("/orders/reconcile/discard", json=discard)
    assert r.json()["closed"] == ["T-C"]
    assert (await client.post("/orders/reconcile/apply")).json()["replayed_count"] == 0
    assert kernel.create_transport_order.await_count == 2


async def test_model_write_prevents_new_orders_and_replay(orders):
    client, kernel, sessions = orders
    assert (await client.post("/orders", json=BODY)).status_code == 200
    kernel.orders.clear()
    target = await _recovery(client)
    async with sessions() as session, plant_model_write_lock(session):
        for endpoint, data in (
            ("/orders", {"destinations": DESTS}),
            ("/orders/batch", {"orders": [{"destinations": DESTS}]}),
            ("/orders/reconcile/apply", target),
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
    target = await _recovery(client)
    kernel.get_transport_order = AsyncMock(side_effect=TimeoutError())
    r = await client.post("/orders/reconcile/apply", json=target)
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


async def test_idempotency_includes_operation_and_original_vehicle_choice(orders):
    client, kernel, _ = orders
    original = (await client.post("/orders", json=BODY)).json()
    assert original["intendedVehicle"] is None
    kernel.orders["T-1"].update(state="BEING_PROCESSED", processingVehicle="V1")
    assert (await client.post("/orders", json=BODY)).json()["reused"]
    for override in (
        {"intendedVehicle": "V1"},
        {"destinations": [{"locationName": "L1", "operation": "Unload cargo"}]},
        {"destinations": DESTS + [{"locationName": "L2", "operation": "NOP"}]},
    ):
        changed = await client.post("/orders", json={**BODY, **override})
        assert changed.status_code == 409 and "幂等键" in changed.json()["detail"]
        assert changed.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert list(kernel.orders) == [original["name"]]


@pytest.mark.parametrize("first", ["readback", "event", "previous_state"])
async def test_running_withdrawal_never_publishes_a_spurious_failure(orders, monkeypatch, first):
    client, kernel, sessions = orders
    await client.post("/orders", json=BODY)
    kernel.orders["T-1"].update(state="BEING_PROCESSED", processingVehicle="V1")
    notify = Mock()
    monkeypatch.setattr("app.application.orders.service.dispatch_webhook", notify)

    async def event(previous, current):
        async with sessions() as session:
            await handle_order_event(session, {
                "previousObjectState": {"name": "T-1", "state": previous},
                "currentObjectState": {"name": "T-1", "state": current},
            })

    async def withdraw(name, immediate):
        # openTCS 7.5 已经结束撤单，HTTP 只能看到最后的 FAILED。
        kernel.orders[name]["state"] = "FAILED"
        if first == "event":
            await event("BEING_PROCESSED", "WITHDRAWN")

    kernel.withdraw_order = AsyncMock(side_effect=withdraw)
    reply = await client.post("/orders/T-1/withdraw")
    assert reply.status_code == 200
    if first == "event":
        assert reply.json()["state"] == "WITHDRAWN" and not reply.json()["pending"]
    else:
        assert reply.json()["state"] == "WITHDRAWING" and reply.json()["pending"]
        assert (await client.post("/orders/T-1/withdraw")).json()["pending"]
        assert (await client.post("/orders", json=BODY)).json()["state"] == "WITHDRAWING"
        assert (await client.post("/orders/reconcile")).json()["diffs"][0]["action"] == "verify"
        assert (await client.post("/orders/reconcile/apply")).json()["count"] == 0
        if first == "readback":
            await event("BEING_PROCESSED", "WITHDRAWN")

    await event("WITHDRAWN", "FAILED")
    await event("WITHDRAWN", "FAILED")
    kernel.withdraw_order.assert_awaited_once()
    assert (await client.get("/orders")).json()["ledger_states"]["T-1"] == "WITHDRAWN"
    assert (await client.get("/orders/T-1/detail")).json()["state"] == "WITHDRAWN"
    assert (await client.post("/orders/reconcile")).json()["diffs"] == []
    changes = (await client.get("/orders/changes?after=0")).json()["changes"]
    assert [item["state"] for item in changes] == ["WITHDRAWING", "WITHDRAWN"]
    assert [c.args[1]["state"] for c in notify.call_args_list] == ["WITHDRAWING", "WITHDRAWN"]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).where(
            OrderEvent.event_type == "kernel_failed_after_withdraw"
        )) == 1
        assert not await session.scalar(
            select(OrderEvent.id).where(OrderEvent.event_type == "terminal_conflict")
        )


@pytest.mark.parametrize("history", ["confirmed", "unrelated", "offline"])
async def test_withdrawal_recovers_missed_event_only_with_fresh_evidence(orders, history):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    kernel.orders["T-1"].update(state="BEING_PROCESSED", processingVehicle="V1")

    async def withdraw(name, immediate):
        kernel.orders[name]["state"] = "FAILED"

    def events(request):
        assert request.url.path == "/v1/events" and int(request.url.params["timeout"]) > 0
        if history == "offline":
            raise httpx.ReadTimeout("events unavailable")
        event = {
            "type": "TransportOrder", "orderName": "T-1", "orderState": "WITHDRAWN",
            "creationTimeStamp": datetime.now(UTC).isoformat(),
        }
        messages = [
            {**event, "orderName": "T-2"},
            {**event, "creationTimeStamp": "2020-01-01T00:00:00Z"},
            {**event, "orderState": "FAILED"},
        ]
        if history == "confirmed":
            messages.insert(0, event)
        return httpx.Response(200, json={"statusMessages": messages})

    kernel.withdraw_order = AsyncMock(side_effect=withdraw)
    async with httpx.AsyncClient(transport=httpx.MockTransport(events)) as http:
        gateway = HttpKernelGateway(base_url="http://kernel/v1", client=http)
        kernel.has_withdrawal_event = gateway.has_withdrawal_event
        reply = await client.post("/orders/T-1/withdraw")
    assert reply.status_code == 200
    expected = "WITHDRAWN" if history == "confirmed" else "WITHDRAWING"
    assert reply.json()["state"] == expected
    assert (await client.get("/orders/T-1/detail")).json()["state"] == expected


async def test_failed_snapshot_cannot_prove_withdrawal_or_hide_a_real_failure(orders):
    client, kernel, sessions = orders
    await client.post("/orders", json=BODY)
    kernel.orders["T-1"].update(state="BEING_PROCESSED", processingVehicle="V1")

    async def timeout(name, immediate):
        kernel.orders[name]["state"] = "FAILED"
        raise TimeoutError()

    kernel.withdraw_order = AsyncMock(side_effect=timeout)
    reply = await client.post("/orders/T-1/withdraw")
    assert reply.json()["state"] == "WITHDRAWING"
    async with sessions() as session:
        current = {"name": "T-1", "state": "FAILED"}
        await handle_order_event(session, {
            "previousObjectState": {"name": "other", "state": "WITHDRAWN"},
            "currentObjectState": current,
        })
        assert await session.scalar(select(OrderLedger.state)) == "WITHDRAWING"
        await handle_order_event(session, {
            "previousObjectState": {"name": "T-1", "state": "BEING_PROCESSED"},
            "currentObjectState": current,
        })
        assert await session.scalar(select(OrderLedger.state)) == "FAILED"


async def test_unconfirmed_cancel_survives_late_snapshots_and_then_completion(orders):
    client, kernel, sessions = orders
    await client.post("/orders", json=BODY)
    kernel.withdraw_order = AsyncMock(side_effect=TimeoutError())
    reply = await client.post("/orders/T-1/withdraw")
    assert reply.json()["pending"] and reply.json()["state"] == "WITHDRAWING"
    assert reply.json()["code"] == "ORDER_WITHDRAWING" and not reply.json()["retryable"]
    assert (await client.post("/orders/reconcile")).json()["diffs"][0]["action"] == "verify"
    async with sessions() as session:
        service = OrderLedgerService(session)
        row = await session.scalar(select(OrderLedger))
        await service.sync_state(row.id, "BEING_PROCESSED")
        assert row.state == "WITHDRAWING"
        await service.sync_state(row.id, "FINISHED")
        assert row.state == "FINISHED"
    kernel.orders["T-1"]["state"] = "WITHDRAWN"
    diff = (await client.post("/orders/reconcile")).json()["diffs"][0]
    assert diff["issue"] == "terminal_conflict" and diff["action"] == "verify"
    conflict = await client.post("/orders/T-1/withdraw")
    assert conflict.status_code == 409 and conflict.json()["code"] == "ORDER_RESULT_UNKNOWN"
    assert conflict.json()["state"] == "RECONCILING" and not conflict.json()["retryable"]
    kernel.withdraw_order.assert_awaited_once()


async def test_preflight_failure_codes_allow_retry_only_before_submission(orders):
    client, kernel, sessions = orders
    kernel.model = minimal_payload()
    kernel.create_transport_order = AsyncMock(wraps=kernel.create_transport_order)

    async def check(code, retryable=False, **changes):
        response = await client.post("/api/orders", json={**BODY, **changes})
        assert response.status_code == 409, response.text
        item = response.json()
        assert item["code"] == code and item["detail"]
        assert item["order"] == BODY["name"] and item["state"] is None
        assert item["retryable"] is retryable

    await check("INVALID_DESTINATION", destinations=[{}])
    await check("LOCATION_NOT_FOUND", destinations=[{"locationName": "missing"}])
    await check("INVALID_OPERATION", destinations=[{"locationName": "L1", "operation": "LOAD"}])
    kernel.model["locations"][0]["locked"] = True
    await check("LOCATION_LOCKED")
    kernel.model["locations"][0]["locked"] = False
    await check("VEHICLE_NOT_FOUND", intendedVehicle="absent")
    kernel.vehicles[0]["state"] = "UNAVAILABLE"
    await check("VEHICLE_OFFLINE", True, intendedVehicle="V1")
    await check("NO_AVAILABLE_VEHICLE", True)
    kernel.vehicles[0]["state"] = "IDLE"
    compute_routes = kernel.compute_routes
    kernel.compute_routes = AsyncMock(return_value=[])
    await check("ROUTE_UNREACHABLE")
    kernel.compute_routes = AsyncMock(side_effect=TimeoutError())
    await check("ROUTE_QUERY_FAILED", True)
    async with sessions() as session:
        assert await session.scalar(select(OrderLedger)) is None
    kernel.create_transport_order.assert_not_called()
    kernel.compute_routes = compute_routes
    assert (await client.post("/api/orders", json=BODY)).status_code == 200
    # 幂等重试应先查账本，不能按变更后的地图拒绝已提交订单。
    kernel.model["locations"] = []
    assert (await client.post("/api/orders", json=BODY)).json()["reused"]
    kernel.create_transport_order.assert_awaited_once()


async def test_cancel_distinguishes_terminal_missing_and_unknown_results(orders):
    client, kernel, _ = orders
    cancel = "/api/orders/T-1/withdraw"
    for response in (await client.get("/api/orders/T-1/detail"), await client.post(cancel)):
        assert response.status_code == 404 and response.json()["code"] == "ORDER_NOT_FOUND"
    await client.post("/api/orders", json=BODY)
    for state, code in (
        ("FINISHED", "ORDER_ALREADY_FINISHED"), ("FAILED", "ORDER_FAILED"),
        ("WITHDRAWN", "ORDER_WITHDRAWN"), ("UNROUTABLE", "ORDER_FAILED"),
    ):
        kernel.orders["T-1"]["state"] = state
        response = await client.post(cancel)
        assert response.status_code == 409 and response.json()["state"] == state
        assert response.json()["code"] == code and not response.json()["retryable"]
    kernel.orders.clear()
    missing = await client.post(cancel)
    assert missing.status_code == 404 and missing.json()["code"] == "ORDER_RESULT_UNKNOWN"
    assert missing.json()["state"] == "RECONCILING"
    kernel.get_transport_order = AsyncMock(side_effect=TimeoutError())
    for response in (await client.get("/api/orders/T-1/detail"), await client.post(cancel)):
        assert response.status_code == 502 and response.json()["code"] == "ORDER_RESULT_UNKNOWN"
    assert not kernel.withdrawn


async def test_route_preflight_checks_operation_specific_location_links(orders):
    client, kernel, _ = orders
    kernel.model = minimal_payload()
    kernel.model["locationTypes"][0]["allowedOperations"] = ["LOAD", "UNLOAD"]
    kernel.model["locations"][0]["links"] = [
        {"pointName": "A", "allowedOperations": ["LOAD"]},
        {"pointName": "B", "allowedOperations": ["UNLOAD"]},
    ]
    kernel.compute_routes = AsyncMock(return_value=[
        {"destinationPoint": "A", "costs": 0, "steps": []}
    ])
    destinations = [
        {"locationName": "L1", "operation": op} for op in ("LOAD", "UNLOAD")
    ]
    response = await client.post("/api/orders", json={**BODY, "destinations": destinations})
    assert response.status_code == 409 and response.json()["code"] == "ROUTE_UNREACHABLE"
    assert not kernel.orders


async def test_integration_permissions_and_manual_operation_boundaries(orders):
    client, kernel, _ = orders
    account = {"username": "erp", "password": "local-test-password"}
    user = await client.post("/api/users", json={**account, "roles": ["integration"]})
    assert user.status_code == 200, user.text
    login = await client.post("/api/auth/login", json=account)
    client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
    me = (await client.get("/api/auth/me")).json()
    assert me["username"] == account["username"]
    assert me["permissions"] == [
        "kernel:read", "map:read", "order:cancel", "order:create", "order:read", "vehicle:read",
    ]
    assert (await client.get("/api/users")).status_code == 403
    assert (await client.post("/api/orders", json=BODY)).status_code == 200
    assert (await client.get("/api/orders/T-1/detail")).status_code == 200
    for path in (
        "T-1/withdraw?immediate=true", "T-1/confirm-result", "reconcile/apply", "reconcile/discard",
    ):
        response = await client.post(
            f"/api/orders/{path}", json={"state": "FINISHED", "reason": "manual"}
        )
        assert response.status_code == 403, response.text
    assert (await client.post("/api/orders/T-1/withdraw")).status_code == 200
    assert kernel.withdrawn == ["T-1"] and not kernel.force_released


async def test_manual_result_requires_missing_order_idle_vehicle_and_audited_reason(orders):
    client, kernel, sessions = orders
    await client.post("/orders", json=BODY)
    kernel.withdraw_order = AsyncMock()
    await client.post("/orders/T-1/withdraw")
    path = "/orders/T-1/confirm-result"
    current = kernel.orders.pop("T-1")
    body = await _confirm(client, "FINISHED", "收到工位交接单")
    kernel.orders["T-1"] = current
    assert (await client.post(path, json=body)).status_code == 409
    assert (await client.post(path, json={**body, "reason": "  "})).status_code == 422
    lookup = kernel.get_transport_order
    kernel.get_transport_order = AsyncMock(side_effect=TimeoutError())
    assert (await client.get("/orders/T-1/detail")).status_code == 502
    assert (await client.post(path, json=body)).status_code == 502
    kernel.get_transport_order = lookup
    kernel.orders.clear()
    kernel.vehicles[0]["state"] = "EXECUTING"
    assert (await client.post(path, json=body)).status_code == 409
    kernel.vehicles[0]["state"] = "IDLE"
    assert (await client.post(path, json=body)).json()["state"] == "FINISHED"
    assert (await client.post(path, json=body)).status_code == 409
    async with sessions() as session:
        audit = await session.scalar(
            select(AuditLog).where(AuditLog.action == "order.result_confirmed")
        )
        assert audit.actor and audit.reason == body["reason"]
        assert audit.before == {"state": "WITHDRAWING"}


async def test_vehicle_pause_is_checked_for_template_batch_and_replay(orders):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    kernel.orders.clear()
    template = await client.post("/order-templates", json={
        "name": "return", "destinations": DESTS, "intendedVehicle": "V1",
    })
    kernel.vehicles[0]["properties"] = {"vda5050:paused": "true"}
    for data in ({"orders": [BODY]}, {"template_id": template.json()["id"]}):
        reply = await client.post("/orders/batch", json=data)
        assert reply.json()["ok_count"] == 0
    result = await client.post("/orders/reconcile/apply", json=await _recovery(client))
    assert result.json()["failed_count"] == 1 and not kernel.orders
    kernel.vehicles[0]["properties"].clear()
    assert (await client.post("/orders/reconcile/apply")).json()["replayed_count"] == 0
    assert not kernel.orders


async def test_site_mode_hides_foreign_data_and_never_calls_local_kernel(orders):
    from app.adapters.persistence.models import Map, Site

    client, kernel, sessions = orders
    async with sessions() as session:
        site = Site(code="remote", name="Other site")
        session.add(site)
        await session.flush()
        foreign = Map(site_id=site.id, code="floor", name="Floor")
        session.add(foreign)
        await OrderLedgerService(session).record_order(site.id, "remote-job", {})
        map_id, site_id = foreign.id, site.id
    kernel.get_transport_order = AsyncMock(side_effect=AssertionError("wrong kernel"))
    assert len((await client.get("/sites")).json()) == 1
    assert (await client.get(f"/maps?site_id={site_id}")).status_code == 403
    assert (await client.get(f"/maps/{map_id}/draft")).status_code == 404
    assert (await client.delete(f"/maps/{map_id}")).status_code == 404
    assert (await client.get("/orders/remote-job/detail")).status_code == 404
    assert (await client.post("/orders/remote-job/withdraw")).status_code == 404
    assert (await client.post("/orders", json={**BODY, "site_code": "remote"})).status_code == 403
    kernel.get_transport_order.assert_not_called()
    assert not kernel.orders and not kernel.withdrawn


async def test_immediate_cancel_needs_terminal_order_and_paused_idle_vehicle(orders):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    path = "/orders/T-1/withdraw?immediate=true"
    vehicle = kernel.vehicles[0]
    vehicle.update(transportOrder="T-1", paused=True)
    kernel.orders["T-1"]["processingVehicle"] = "V1"
    assert (await client.post(path)).status_code == 409
    kernel.orders["T-1"]["state"] = "FAILED"
    for patch in ({"paused": False}, {"paused": True, "state": "EXECUTING"}):
        vehicle.update(patch)
        assert (await client.post(path)).status_code == 409
    assert not kernel.force_released


async def test_automatic_dispatch_skips_unconfirmed_and_faulted_vehicles(orders):
    client, kernel, _ = orders
    default = kernel.vehicles[0]
    kernel.vehicles = [
        {**default, "name": "a", "paused": True},
        {**default, "name": "b", "state": "ERROR"},
        {**default, "name": "c", "paused": None},
        {**default, "name": "d", "transportOrder": "finished"},
        {**default, "name": "e"},
    ]
    kernel.orders["finished"] = {"name": "finished", "state": "FINISHED"}
    r = await client.post("/orders", json=BODY)
    assert r.status_code == 200 and r.json()["intendedVehicle"] is None
    assert "intendedVehicle" not in kernel.orders[BODY["name"]]["payload"]
    assert {name for name, *_ in kernel.route_queries} == {"e"}
    for name in "abcd":
        batch = await client.post("/orders/batch", json={
            "orders": [{"destinations": DESTS, "intendedVehicle": name}],
        })
        assert batch.json()["ok_count"] == 0
    assert set(kernel.orders) == {"finished", BODY["name"]}


async def test_discard_cannot_close_an_order_still_on_a_vehicle(orders):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    kernel.orders.clear()
    kernel.vehicles[0]["transportOrder"] = BODY["name"]
    target = await _recovery(client, "discard")
    response = await client.post("/orders/reconcile/discard", json=target)
    assert response.status_code == 409
    item = (await client.get("/orders/list")).json()["items"][0]
    assert item["state"] == "LOST" and item["vehicle"] == "V1"
    assert item["execution_unconfirmed"]
    # The vehicle clearing this order later cannot turn it back into a queued order.
    kernel.vehicles[0]["transportOrder"] = None
    replay = await client.post("/orders/reconcile/apply", json=await _recovery(client))
    assert not replay.json()["replayed_count"] and not kernel.orders


async def test_kernel_outage_before_reservation_can_retry_the_same_request(orders):
    client, kernel, sessions = orders
    healthy = kernel.list_vehicles
    kernel.list_vehicles = AsyncMock(side_effect=TimeoutError())
    rejected = await client.post("/api/orders", json=BODY)
    assert rejected.status_code == 502
    assert rejected.json()["code"] == "KERNEL_UNAVAILABLE"
    assert rejected.json()["retryable"] and rejected.json()["state"] is None
    async with sessions() as session:
        assert await session.scalar(select(OrderLedger)) is None
    kernel.list_vehicles = healthy
    kernel.create_transport_order = AsyncMock(side_effect=TimeoutError())
    unknown = await client.post("/api/orders", json=BODY)
    assert unknown.status_code == 502
    assert unknown.json()["code"] == "ORDER_RESULT_UNKNOWN"
    assert not unknown.json()["retryable"] and unknown.json()["state"] == "RECONCILING"


def _queued_terminal(before: dict) -> dict:
    return {
        **before, "state": "FAILED", "processingVehicle": None,
        "history": {"entries": [
            {"eventCode": "tcs:history:orderCreated"},
            {"eventCode": "tcs:history:orderReachedFinalState"},
        ]},
    }


@pytest.mark.parametrize("event_first", [True, False])
@pytest.mark.parametrize("intended", ["V1", None])
async def test_withdraw_unassigned_order_confirms_once_without_failure(
    orders, event_first, intended, monkeypatch
):
    client, kernel, sessions = orders
    await client.post("/orders", json={**BODY, "intendedVehicle": intended})
    before = {"name": "T-1", "creationTime": datetime.now(UTC).isoformat(),
              "state": "DISPATCHABLE", "intendedVehicle": intended}
    kernel.orders["T-1"] = before
    failed = _queued_terminal(before)
    notify = Mock()
    monkeypatch.setattr("app.application.orders.service.dispatch_webhook", notify)

    async def event():
        async with sessions() as session:
            await handle_order_event(session, {
                "previousObjectState": before, "currentObjectState": failed,
            })

    async def withdraw(name, immediate):
        kernel.orders[name] = failed
        if event_first:
            await event()

    kernel.withdraw_order = AsyncMock(side_effect=withdraw)
    result = await client.post("/orders/T-1/withdraw")
    assert result.status_code == 200 and result.json()["state"] == "WITHDRAWN", result.text
    assert not result.json()["pending"]
    await event()
    details = (await client.get("/orders/T-1/detail")).json()
    assert details["state"] == "WITHDRAWN" and details["kernel_state"] == "FAILED"
    assert not (await client.post("/orders/reconcile")).json()["diffs"]
    changes = (await client.get("/orders/changes?after=0")).json()["changes"]
    assert [item["state"] for item in changes] == ["WITHDRAWING", "WITHDRAWN"]
    assert [c.args[1]["state"] for c in notify.call_args_list] == ["WITHDRAWING", "WITHDRAWN"]
    kernel.withdraw_order.assert_awaited_once()


@pytest.mark.parametrize("case", ["timeout", "replaced", "assigned", "missing_history", "running"])
async def test_queued_cancellation_never_assumes_success_from_failed_alone(orders, case):
    client, kernel, sessions = orders
    await client.post("/orders", json=BODY)
    before = {"name": "T-1", "state": "DISPATCHABLE", "creationTime": datetime.now(UTC).isoformat()}
    kernel.orders["T-1"] = before
    failed = _queued_terminal(before)
    if case == "assigned":
        failed["history"]["entries"].insert(1, {"eventCode": "tcs:history:orderAssignedToVehicle"})
    if case == "replaced":
        failed["creationTime"] = "2030-01-01T00:00:00Z"
    if case == "missing_history":
        failed.pop("history")
    if case == "running":
        failed["processingVehicle"] = "V1"

    async def withdraw(name, immediate):
        kernel.orders[name] = failed
        if case == "timeout":
            raise TimeoutError()

    kernel.withdraw_order = AsyncMock(side_effect=withdraw)
    result = await client.post("/orders/T-1/withdraw")
    assert result.json()["state"] == "WITHDRAWING" and result.json()["pending"]
    async with sessions() as session:
        previous = {**before, "state": "BEING_PROCESSED"} if case == "running" else before
        await handle_order_event(session, {
            "previousObjectState": previous, "currentObjectState": failed,
        })
    await client.post("/orders/reconcile/apply")
    expected = "FAILED" if case == "running" else "WITHDRAWING"
    assert (await client.get("/orders/T-1/detail")).json()["state"] == expected
    kernel.withdraw_order.assert_awaited_once()


async def test_queued_withdrawal_readback_recovers_without_second_command(orders):
    client, kernel, _ = orders
    await client.post("/orders", json=BODY)
    before = {"name": "T-1", "state": "DISPATCHABLE", "creationTime": datetime.now(UTC).isoformat()}
    kernel.orders["T-1"] = before
    lookup = kernel.get_transport_order

    async def withdraw(name, immediate):
        kernel.orders[name] = _queued_terminal(before)
        kernel.get_transport_order = AsyncMock(side_effect=TimeoutError())

    kernel.withdraw_order = AsyncMock(side_effect=withdraw)
    assert (await client.post("/orders/T-1/withdraw")).json()["pending"]
    kernel.get_transport_order = lookup
    assert (await client.post("/orders/T-1/withdraw")).json()["state"] == "WITHDRAWN"
    kernel.withdraw_order.assert_awaited_once()
