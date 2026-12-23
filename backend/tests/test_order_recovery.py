"""Recovery requests are scoped to one action, one ledger revision and one execution."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.adapters.persistence.models import AuditLog, OrderLedger
from app.application.orders import sync
from tests.fakes import minimal_payload
from tests.test_api_smoke import api  # noqa: F401
from tests.test_order_submission import BODY, orders  # noqa: F401

NAME = BODY["name"]
DETAIL = f"/orders/{NAME}/detail"
CONFIRM = f"/orders/{NAME}/confirm-result"
APPLY = "/orders/reconcile/apply"
DISCARD = "/orders/reconcile/discard"
REASON = "已核对车辆和工位交接记录"


def recovery(detail, action="replay"):
    return {
        "orders": [NAME], "reason": REASON, "action": action,
        "recovery_tokens": {NAME: detail["recovery_token"]},
    }


async def start(pair):
    client, kernel, _ = pair
    assert (await client.post("/orders", json=BODY)).status_code == 200
    kernel.orders.clear()
    detail = (await client.get(DETAIL)).json()
    assert detail["can_recover"] and detail["replay_allowed"]
    return detail


async def send(sessions, frame):
    async with sessions() as session:
        return await sync.handle_order_event(session, frame)


async def test_deleted_completion_cannot_be_replayed_or_discarded(orders):  # noqa: F811
    client, kernel, sessions = orders
    missing = await start(orders)
    cursor = (await client.get("/orders/changes")).json()["next"]
    frame = {
        "currentObjectState": None,
        "previousObjectState": {"name": NAME, "state": "FINISHED", "processingVehicle": "V1"},
    }
    for _ in range(2):
        assert await send(sessions, frame)
    detail = (await client.get(DETAIL)).json()
    assert detail["state"] == "FINISHED" and detail["vehicle"] == "V1"
    assert "recovery_token" not in detail
    changes = (await client.get(f"/orders/changes?after={cursor}")).json()
    assert [c["state"] for c in changes["changes"]] == ["FINISHED"]
    assert (await client.post(APPLY, json=recovery(missing))).json()["failed_count"] == 1
    assert (await client.post(DISCARD, json=recovery(missing, "discard"))).status_code == 409
    assert not kernel.orders and not kernel.withdrawn


@pytest.mark.parametrize("source", ["snapshot", "sse", "deletion"])
async def test_execution_history_blocks_replay_even_without_assignment(orders, source):  # noqa: F811
    client, kernel, sessions = orders
    missing = await start(orders)
    observation = {
        "name": NAME, "state": "DISPATCHABLE",
        "history": {"entries": [{"eventCode": "tcs:history:orderAssignedToVehicle"}]},
    }
    if source == "snapshot":
        kernel.orders[NAME] = observation
        await client.get("/orders")
        kernel.orders.clear()
    else:
        previous = observation
        current = None if source == "deletion" else {"name": NAME, "state": "DISPATCHABLE"}
        assert await send(sessions, {
            "currentObjectState": current, "previousObjectState": previous,
        })
    detail = (await client.get(DETAIL)).json()
    assert not detail["replay_allowed"] and detail["execution_unconfirmed"]
    assert detail["recovery_token"] != missing["recovery_token"]
    assert not (await client.post(APPLY, json=recovery(detail))).json()["replayed_count"]
    assert (await client.post(DISCARD, json=recovery(detail, "discard"))).status_code == 409
    assert not kernel.orders


@pytest.mark.parametrize("via", ["sse", "snapshot", "truck"])
async def test_conflict_survives_detachment_and_requires_all_trucks(orders, via):  # noqa: F811
    client, kernel, sessions = orders
    await start(orders)
    first = {"name": NAME, "state": "BEING_PROCESSED", "processingVehicle": "V1"}
    second = {**first, "processingVehicle": "V2"}
    assert await send(sessions, first)
    before = (await client.get(DETAIL)).json()
    body = {"state": "FINISHED", "reason": REASON, "recovery_token": before["recovery_token"]}
    truck = {**kernel.vehicles[0], "name": "V2", "state": "EXECUTING", "driving": True}
    kernel.vehicles.append(truck)
    if via == "sse":
        assert await send(sessions, {"previousObjectState": first, "currentObjectState": second})
    elif via == "snapshot":
        kernel.orders[NAME] = second
        await client.get(DETAIL)
        kernel.orders.clear()
    else:
        truck["transportOrder"] = NAME
        assert (await client.post(CONFIRM, json=body)).status_code == 409
        truck["transportOrder"] = None
    detail = (await client.get(DETAIL)).json()
    assert detail["conflicting_vehicles"] == ["V1", "V2"]
    assert detail["vehicle_conflict"] and not detail["replay_allowed"]
    assert detail["recovery_token"] != body["recovery_token"]
    old = dict(body)
    body["recovery_token"] = detail["recovery_token"]
    assert (await client.post(CONFIRM, json=body)).status_code == 409
    kernel.vehicles.pop()
    assert (await client.post(CONFIRM, json=body)).status_code == 409
    kernel.vehicles.append({**truck, "state": "IDLE", "driving": False})
    assert (await client.post(CONFIRM, json=old)).status_code == 409
    assert (await client.post(CONFIRM, json=body)).json()["state"] == "FINISHED"
    assert (await client.get(DETAIL)).json()["conflicting_vehicles"] == ["V1", "V2"]


async def test_recovery_refuses_mismatched_vda_identity(orders):  # noqa: F811
    client, kernel, _ = orders
    detail = await start(orders)
    kernel.model = minimal_payload()
    kernel.model["vehicles"][0]["properties"] = {
        "vda5050:manufacturer": "Maker", "vda5050:serialNumber": "SN-1",
    }
    kernel.vehicles[0]["properties"] = {
        "vda5050:manufacturer": "Maker", "vda5050:serialNumber": "SN-2",
    }
    r = await client.post(CONFIRM, json={
        "state": "WITHDRAWN", "reason": REASON, "recovery_token": detail["recovery_token"],
    })
    assert r.status_code == 409 and "车端标识" in r.json()["detail"]


async def test_default_periodic_reconcile_recovers_only_known_orders(orders, monkeypatch):  # noqa: F811
    client, kernel, sessions = orders
    await start(orders)
    cursor = (await client.get("/orders/changes")).json()["next"]
    kernel.orders[NAME] = {"name": NAME, "state": "FINISHED", "processingVehicle": "V1"}
    kernel.orders["untracked"] = {"name": "untracked", "state": "ACTIVE"}
    stop = asyncio.Event()
    kernel.aclose = AsyncMock(side_effect=stop.set)
    monkeypatch.setattr(sync, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    for _ in range(2):
        stop.clear()
        await sync.run_periodic_reconcile(sessions, lambda: kernel, stop, 300, False)
    detail = (await client.get(DETAIL)).json()
    assert detail["state"] == "FINISHED" and detail["vehicle"] == "V1"
    changes = (await client.get(f"/orders/changes?after={cursor}")).json()
    assert [item["state"] for item in changes["changes"]] == ["FINISHED"]
    async with sessions() as session:
        assert (await session.scalars(select(OrderLedger.kernel_name))).all() == [NAME]
    assert kernel.triggered == 1 and not kernel.withdrawn


async def test_stream_disconnect_wakes_reconcile_and_backs_off(session_factory, monkeypatch):
    stop, wake = asyncio.Event(), asyncio.Event()

    async def stream():
        if False:
            yield None
        raise OSError("lost connection")

    async def reconnect(delay):
        assert wake.is_set() and delay == 1.0
        wake.clear()
        stop.set()

    kernel = SimpleNamespace(sse=stream, aclose=AsyncMock())
    monkeypatch.setattr(sync, "asyncio", SimpleNamespace(
        sleep=reconnect, CancelledError=asyncio.CancelledError,
    ))
    await sync.run_order_sync(session_factory, lambda: kernel, stop, reconcile_wakeup=wake)
    assert wake.is_set()
    kernel.aclose.assert_awaited_once()


async def test_stale_replay_never_turns_into_withdrawal(orders):  # noqa: F811
    client, kernel, sessions = orders
    missing = await start(orders)
    for invalid in (
        {"orders": [NAME]}, recovery(missing, "discard"),
        {**recovery(missing), "reason": " "}, {**recovery(missing), "orders": [NAME, "other"]},
    ):
        assert (await client.post(APPLY, json=invalid)).status_code == 422
    assert await send(sessions, {"name": NAME, "state": "FINISHED"})
    kernel.orders[NAME] = {"name": NAME, "state": "BEING_PROCESSED", "processingVehicle": "V1"}
    result = (await client.post(APPLY, json=recovery(missing))).json()
    assert result["failed_count"] == 1 and result["replayed_count"] == 0
    assert not kernel.withdrawn and kernel.triggered == 1


async def test_replay_instance_rejects_old_receipts_and_spent_tokens(orders):  # noqa: F811
    client, kernel, sessions = orders
    missing = await start(orders)
    replay = recovery(missing)
    result = (await client.post(APPLY, json=replay)).json()
    assert result["replayed_count"] == 1
    props = kernel.orders[NAME]["payload"]["properties"]
    assert props[0]["key"] == "rcs:replayId"
    old = {"name": NAME, "state": "FINISHED", "processingVehicle": "V1"}
    frame = {"currentObjectState": None, "previousObjectState": old}
    assert not await send(sessions, frame)
    kernel.orders[NAME] = old
    assert (await client.post("/orders", json=BODY)).status_code == 409
    assert (await client.post(f"/orders/{NAME}/withdraw")).status_code == 409
    assert (await client.get(DETAIL)).status_code == 409
    snapshot = (await client.get("/orders")).json()
    assert NAME not in snapshot["kernel_orders"]
    assert snapshot["ledger_states"][NAME] == "RECONCILING"
    row = (await client.get("/orders/list")).json()["items"][0]
    assert row["state"] == "RECONCILING" and not row["kernel_state"] and not row["vehicle"]
    assert (await client.post(APPLY)).json()["count"] == 0
    kernel.orders.clear()
    assert (await client.post(APPLY, json=replay)).json()["failed_count"] == 1
    assert (await client.post(DISCARD, json=recovery(missing, "discard"))).status_code == 409
    assert not kernel.orders and not kernel.withdrawn and kernel.triggered == 2
    async with sessions() as session:
        order = await session.scalar(select(OrderLedger))
        assert order.state == "CREATED" and order.processing_vehicle is None
        audit = await session.scalar(select(AuditLog).where(
            AuditLog.action == "order.reconcile_applied", AuditLog.ok,
        ).order_by(AuditLog.created_at))
        assert audit.reason == REASON
    current = {**old, "properties": {props[0]["key"]: props[0]["value"]}}
    assert await send(sessions, {**frame, "previousObjectState": current})
    assert (await client.get(DETAIL)).json()["state"] == "FINISHED"


async def test_stale_discard_batch_has_no_partial_effects(orders):  # noqa: F811
    client, kernel, sessions = orders
    first = await start(orders)
    second = {**BODY, "name": "T-2", "idempotency_key": "req-2"}
    assert (await client.post("/orders", json=second)).status_code == 200
    kernel.orders.clear()
    detail = (await client.get("/orders/T-2/detail")).json()
    body = recovery(first, "discard")
    body["orders"].append("T-2")
    body["recovery_tokens"]["T-2"] = "expired"
    assert (await client.post(DISCARD, json=body)).status_code == 409
    async with sessions() as session:
        assert (await session.scalars(select(OrderLedger.state))).all() == ["CREATED", "CREATED"]
    body["recovery_tokens"]["T-2"] = detail["recovery_token"]
    assert (await client.post(DISCARD, json=body)).json()["closed"] == [NAME, "T-2"]
    changes = (await client.get("/orders/changes?after=0")).json()["changes"]
    assert [item["state"] for item in changes] == ["WITHDRAWN", "WITHDRAWN"]


async def test_ambiguous_replay_never_adopts_previous_attempt(orders):  # noqa: F811
    client, kernel, _ = orders
    missing = await start(orders)

    async def replay(name, payload):
        kernel.orders[name] = {"name": name, "state": "FINISHED", "processingVehicle": "V1"}
        raise TimeoutError()

    kernel.create_transport_order = AsyncMock(side_effect=replay)
    assert (await client.post(APPLY, json=recovery(missing))).json()["failed_count"] == 1
    assert (await client.post("/orders", json=BODY)).status_code == 409
    assert (await client.post(APPLY)).json()["count"] == 0
    kernel.orders.clear()
    detail = (await client.get(DETAIL)).json()
    assert detail["state"] == "RECONCILING" and not detail["replay_allowed"]
    assert not detail["vehicle"]
    assert (await client.post(APPLY, json=recovery(detail))).json()["failed_count"] == 1
    kernel.create_transport_order.assert_awaited_once()
    payload = kernel.create_transport_order.await_args.args[1]
    kernel.orders[NAME] = {
        "name": NAME, "state": "FINISHED", "processingVehicle": "V1",
        "properties": payload["properties"],
    }
    assert (await client.post(APPLY)).json()["count"] == 1
    assert (await client.get(DETAIL)).json()["state"] == "FINISHED"


async def test_uncertain_missing_order_can_be_confirmed_finished_with_evidence(orders):  # noqa: F811
    client, kernel, _ = orders
    missing = await start(orders)
    body = {"state": "FINISHED", "reason": REASON}
    assert (await client.post(CONFIRM, json=body)).status_code == 422
    body["recovery_token"] = missing["recovery_token"]
    assert (await client.post(CONFIRM, json=body)).status_code == 200
    detail = (await client.get(DETAIL)).json()
    assert detail["events"][-1]["kernel_state"] == "MANUAL"
    assert detail["events"][-1]["state"] == detail["state"] == "FINISHED"
    assert not kernel.orders and kernel.triggered == 1
