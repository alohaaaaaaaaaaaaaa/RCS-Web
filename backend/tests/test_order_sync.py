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


async def test_flat_payload_still_supported(session: AsyncSession) -> None:
    _, ledger = await setup(session)
    assert await handle_order_event(session, {"name": "TOrder-SYNC", "state": "ACTIVE"}) is True
    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "CREATED"  # ACTIVE → CREATED（语义不变）


async def test_unknown_order_ignored(session: AsyncSession) -> None:
    await setup(session)
    assert await handle_order_event(session, {"name": "OTHER", "state": "ACTIVE"}) is False
    assert await handle_order_event(session, {"state": "ACTIVE"}) is False
