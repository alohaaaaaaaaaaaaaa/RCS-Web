"""订单事件同步测试：kernel 事件 → 账本状态收敛。"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import OrderLedger, Site
from app.application.orders.service import OrderLedgerService
from app.application.orders.sync import handle_order_event


class FakeGateway:
    async def list_transport_orders(self):
        return []


async def setup(session: AsyncSession) -> tuple[Site, OrderLedger]:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    session.add(site)
    await session.commit()
    svc = OrderLedgerService(session, FakeGateway())
    ledger, _ = await svc.record_order(site.id, "TOrder-SYNC", {"destinations": []})
    return site, ledger


async def test_event_updates_ledger(session: AsyncSession) -> None:
    _, ledger = await setup(session)
    updated = await handle_order_event(
        session,
        {
            "currentObjectState": {"name": "TOrder-SYNC", "state": "BEING_PROCESSED"},
            "previousObjectState": None,
        },
    )
    assert updated is True
    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "DISPATCHED"

    await handle_order_event(
        session,
        {
            "currentObjectState": {"name": "TOrder-SYNC", "state": "FINISHED"},
            "previousObjectState": {"name": "TOrder-SYNC", "state": "BEING_PROCESSED"},
        },
    )
    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "FINISHED"
    assert row.finished_at is not None


async def test_assignment_survives_late_frames_and_kernel_cleanup(db, caplog):
    _, sessions = db
    async with sessions() as session:
        _, row = await setup(session)
        order_id = row.id
        frame = {"name": row.kernel_name, "state": {"state": "BEING_PROCESSED"}}
        await handle_order_event(session, frame)
        # The assignment arrived without another state transition.
        await handle_order_event(session, {"currentObjectState": {
            **frame, "processingVehicle": "V1",
        }})
    async with sessions() as session:
        row = await session.get(OrderLedger, order_id)
        assert row.state == "DISPATCHED" and row.processing_vehicle == "V1"
        await handle_order_event(session, {
            "name": row.kernel_name, "state": "FINISHED", "processingVehicle": None,
        })
        await handle_order_event(session, {**frame, "processingVehicle": "V2"})
        assert "conflicting processing vehicle" in caplog.text
    async with sessions() as session:
        row = await session.get(OrderLedger, order_id)
        assert row.state == "FINISHED" and row.processing_vehicle == "V1"


async def test_only_the_same_orders_previous_assignment_can_fill_a_gap(session):
    _, row = await setup(session)
    current = {"name": row.kernel_name, "state": "FINISHED", "processingVehicle": None}
    previous = {"state": "BEING_PROCESSED", "processingVehicle": {"name": "V1"}}
    await handle_order_event(session, {
        "currentObjectState": current,
        "previousObjectState": {**previous, "name": "unrelated"},
    })
    assert row.processing_vehicle is None
    await handle_order_event(session, {
        "currentObjectState": current,
        "previousObjectState": {**previous, "name": row.kernel_name},
    })
    await session.refresh(row)
    assert row.processing_vehicle == "V1"


async def test_flat_payload_still_supported(session: AsyncSession) -> None:
    _, ledger = await setup(session)
    assert await handle_order_event(session, {"name": "TOrder-SYNC", "state": "ACTIVE"}) is True
    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "CREATED"  # ACTIVE → CREATED（语义不变）


async def test_unknown_order_ignored(session: AsyncSession) -> None:
    await setup(session)
    assert await handle_order_event(session, {"name": "OTHER", "state": "ACTIVE"}) is False
    assert await handle_order_event(session, {"state": "ACTIVE"}) is False


async def test_withdraw_race_keeps_withdrawn(db) -> None:
    """撤单与 SSE 同步并发：旧会话里的 DISPATCHABLE 不能把已撤销覆盖成 FAILED。"""
    from sqlalchemy import select

    from app.adapters.persistence.models import OrderEvent

    _, Session = db
    async with Session() as s1:
        site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
        s1.add(site)
        await s1.commit()
        ledger, _ = await OrderLedgerService(s1, FakeGateway()).record_order(
            site.id, "TOrder-RACE", {"destinations": []}
        )
        order_id = ledger.id

    # 另一个会话提前读到 DISPATCHABLE（模拟 SSE worker 的旧快照）
    async with Session() as s_stale:
        stale = await s_stale.get(OrderLedger, order_id)
        assert stale is not None
        await s_stale.commit()

        # 撤单接口写 WITHDRAWN 并提交
        async with Session() as s_withdraw:
            await OrderLedgerService(s_withdraw, FakeGateway()).sync_state(order_id, "WITHDRAWN")

        # 旧会话此时收到内核 FAILED
        await OrderLedgerService(s_stale, FakeGateway()).sync_state(order_id, "FAILED")

        row = await s_stale.get(OrderLedger, order_id)
        assert row is not None
        assert row.state == "WITHDRAWN"
        events = (
            await s_stale.execute(
                select(OrderEvent).where(OrderEvent.order_id == order_id)
            )
        ).scalars().all()
        assert any(e.event_type == "kernel_failed_after_withdraw" for e in events)


async def test_empty_site_waits_until_next_reconcile(session_factory, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.orders import sync
    from tests.fakes import FakeKernel

    stop = asyncio.Event()
    sleep = AsyncMock()
    monkeypatch.setattr(sync, "asyncio", SimpleNamespace(sleep=sleep))
    kernel = FakeKernel()
    kernel.aclose = AsyncMock(side_effect=stop.set)
    await sync.run_periodic_reconcile(session_factory, lambda: kernel, stop, 300, True)
    assert [call.args for call in sleep.await_args_list] == [(10,), (300,)]
