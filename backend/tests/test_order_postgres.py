"""需要 RCS_TEST_POSTGRES_URL 的订单回归，所有写入位于独立测试 schema。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from app.adapters.persistence.models import AuditLog, OrderEvent, OrderLedger, Site, User
from app.api.orders import list_order_history
from app.application.orders.service import OrderLedgerService
from app.application.orders.sync import handle_order_event
from app.core.model_lock import order_submission_lock
from tests.fakes import FakeKernel


async def test_withdrawal_does_not_block_sse_while_checking_history(pg_session_factory):
    kernel = FakeKernel()
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        session.add(site)
        await session.commit()
        service = OrderLedgerService(session, kernel)
        order, _ = await service.record_order(site.id, "Race", {})
        await service.begin_withdrawal(order, "BEING_PROCESSED")

        async def history(name, since):
            # HTTP 已读到 FAILED，查事件期间另一数据库连接收到撤单确认。
            async with pg_session_factory() as stream:
                await handle_order_event(stream, {"name": name, "state": "WITHDRAWN"})
            return False

        kernel.has_withdrawal_event = AsyncMock(side_effect=history)
        result = await service.withdrawal_result(order, "FAILED")
        kernel.has_withdrawal_event.assert_awaited_once()
        assert result.state == "WITHDRAWN"
        events = await session.scalars(select(OrderEvent).where(
            OrderEvent.order_id == order.id, OrderEvent.event_type == "state_changed"
        ).order_by(OrderEvent.seq))
        assert [event.payload["to"] for event in events] == ["WITHDRAWING", "WITHDRAWN"]


async def test_postgres_location_and_vehicle_search_before_limit(pg_session_factory):
    kernel = FakeKernel()
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        user = User(username="tester", password_hash="unused")
        session.add_all([site, user])
        await session.flush()
        now = datetime.now(UTC)
        for i in range(20):
            session.add(OrderLedger(
                site_id=site.id, kernel_name=f"Order-{i}", kind="transport",
                state="FINISHED", created_at=now - timedelta(minutes=i),
                payload={
                    "intendedVehicle": f"V-{i}",
                    "destinations": [
                        {"locationName": "A"},
                        {"locationName": f"北区-Dock-{i}%"},
                    ],
                },
            ))
        await session.commit()
        for query in ("北区-dock-19%", "v-19"):
            page = await list_order_history(session, user, user, kernel, limit=1, q=query)
            assert [r["name"] for r in page["items"]] == ["Order-19"]
            assert not page["more"]


async def test_postgres_concurrent_idempotent_submission(pg_session_factory, monkeypatch):
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        user = User(username="tester", password_hash="unused")
        session.add_all([site, user])
        await session.flush()
        site_id, actor = site.id, user.id
        await session.commit()

    kernel = FakeKernel()
    kernel.create_transport_order = AsyncMock(wraps=kernel.create_transport_order)
    gate = asyncio.Barrier(2)
    find = OrderLedgerService.find_by_idempotency

    async def synchronized_lookup(self, site, key):
        # 强制两个独立事务在任一个 INSERT 执行前均读到空结果。
        row = await find(self, site, key)
        if row is None:
            await gate.wait()
        return row

    monkeypatch.setattr(OrderLedgerService, "find_by_idempotency", synchronized_lookup)

    async def submit(name):
        async with pg_session_factory() as session, order_submission_lock(session):
            svc = OrderLedgerService(session, kernel)
            ledger, reused, error = await svc.submit(
                site_id, name, {"destinations": [{"locationName": "L1"}]}, actor, "same-key"
            )
            return ledger.id, reused, error

    async with asyncio.timeout(10):
        results = await asyncio.gather(submit("Order-A"), submit("Order-B"))
    assert results[0][0] == results[1][0]
    assert sorted(reused for _, reused, _ in results) == [False, True]
    assert all(error is None for _, reused, error in results if not reused)
    kernel.create_transport_order.assert_awaited_once()
    async with pg_session_factory() as session:
        ledger = (await session.scalars(select(OrderLedger))).one()
        assert ledger.state == "CREATED" and ledger.kernel_name in kernel.orders
        assert await session.scalar(
            select(func.count()).select_from(OrderEvent).where(OrderEvent.event_type == "created")
        ) == 1
        audit = (await session.scalars(select(AuditLog))).one()
        assert audit.ok and audit.target_id == ledger.kernel_name


async def test_postgres_concurrent_auto_names_same_millisecond(pg_session_factory, monkeypatch):
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        user = User(username="tester", password_hash="unused")
        session.add_all([site, user])
        await session.commit()
        site_id, actor = site.id, user.id

    monkeypatch.setattr("app.application.orders.service._now_ms", lambda: 1797823369239)
    kernel = FakeKernel()
    kernel.create_transport_order = AsyncMock(wraps=kernel.create_transport_order)
    gate = asyncio.Barrier(2)

    async def dispatch(key):
        async with pg_session_factory() as session, order_submission_lock(session):
            await gate.wait()
            ledger, reused, error = await OrderLedgerService(session, kernel).dispatch(
                site_id, None, [{"locationName": key}], None, actor, key
            )
            assert not reused and error is None
            return ledger.kernel_name

    async with asyncio.timeout(10):
        names = await asyncio.gather(dispatch("L1"), dispatch("L2"))
    assert sorted(names) == ["TOrder-1797823369239", "TOrder-1797823369240"]
    assert set(kernel.orders) == set(names)
    assert kernel.create_transport_order.await_count == 2
    async with pg_session_factory() as session:
        query = select(OrderLedger).order_by(OrderLedger.idempotency_key)
        rows = (await session.scalars(query)).all()
        assert [row.kernel_name for row in rows] == names
        for row, key in zip(rows, ("L1", "L2"), strict=True):
            assert row.state == "CREATED" and row.idempotency_key == key
            assert row.payload == kernel.orders[row.kernel_name]["payload"]
            assert row.payload["destinations"] == [{"locationName": key}]
        audits = (await session.scalars(select(AuditLog))).all()
        assert sorted(a.target_id for a in audits) == sorted(names)
        assert all(a.ok and a.action == "order.created" and a.actor == actor for a in audits)


async def test_postgres_large_kernel_snapshot_uses_one_array_parameter(pg_session_factory):
    """asyncpg 单条语句最多 32767 个参数，内核快照可能更大。"""
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        session.add(site)
        await session.flush()
        for name in ("Old", "T-32999"):
            session.add(OrderLedger(
                site_id=site.id, kernel_name=name, state="FINISHED", kind="transport", payload={}
            ))
        await session.commit()
        result = await OrderLedgerService(session).current_states(
            site.id, [f"T-{i}" for i in range(33000)]
        )
        assert list(result) == ["T-32999"]
