"""需要 RCS_TEST_POSTGRES_URL 的订单回归，所有写入位于独立测试 schema。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from app.adapters.persistence.models import AuditLog, OrderEvent, OrderLedger, Site, User
from app.api.orders import list_order_history
from app.application.orders.service import OrderLedgerService, recovery_token
from app.application.orders.sync import handle_order_event
from app.core.model_lock import order_submission_lock
from tests.fakes import FakeKernel


async def test_postgres_sse_and_snapshot_persist_one_assignment(pg_session_factory):
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        session.add(site)
        await session.flush()
        site_id = site.id
        order, _ = await OrderLedgerService(session).record_order(
            site_id, "Race", {"destinations": [{"locationName": "L1"}]}, requested_vehicle="",
        )
        order_id = order.id

    receipt = {"name": "Race", "state": "BEING_PROCESSED", "processingVehicle": "Truck-1"}
    gate = asyncio.Barrier(2)

    async def observe(stream):
        async with pg_session_factory() as session:
            # Both readers initially see an unassigned order.
            stale = await session.get(OrderLedger, order_id)
            assert stale.processing_vehicle is None
            await gate.wait()
            if stream:
                await handle_order_event(session, {"currentObjectState": receipt})
            else:
                await OrderLedgerService(session).remember_assignments(site_id, [receipt])

    async with asyncio.timeout(10):
        await asyncio.gather(observe(True), observe(False))
    async with pg_session_factory() as session:
        svc = OrderLedgerService(session)
        await svc.sync_state(order_id, "FINISHED")
        await svc.remember_assignments(site_id, [{**receipt, "processingVehicle": "Truck-2"}])
        await session.commit()
    async with pg_session_factory() as session:
        ledger = await session.get(OrderLedger, order_id)
        assert ledger.processing_vehicle == "Truck-1" and ledger.state == "FINISHED"
        assert ledger.conflicting_vehicles == ["Truck-1", "Truck-2"]
        assert ledger.requested_vehicle == "" and "intendedVehicle" not in ledger.payload
        events = await session.scalars(select(OrderEvent).where(
            OrderEvent.order_id == order_id, OrderEvent.event_type == "state_changed"
        ).order_by(OrderEvent.seq))
        assert [event.payload["to"] for event in events] == ["DISPATCHED", "FINISHED"]


async def test_assignment_after_reconcile_snapshot_blocks_manual_replay(pg_session_factory):
    kernel = FakeKernel()
    async with pg_session_factory() as session:
        site = Site(code="site-001", name="Test")
        session.add(site)
        await session.flush()
        svc = OrderLedgerService(session, kernel)
        stale, _ = await svc.record_order(
            site.id, "Late", {"destinations": [{"locationName": "L1"}]}, requested_vehicle="",
        )
        reconcile = svc.reconcile

        async def observe_after_snapshot(site_id):
            result = await reconcile(site_id)
            assert result["diffs"][0]["action"] == "verify"
            assert result["diffs"][0]["replay_allowed"]
            async with pg_session_factory() as stream:
                # This was the last kernel event before disconnection.
                await handle_order_event(stream, {
                    "name": "Late", "state": "BEING_PROCESSED", "processingVehicle": "V1",
                })
            assert stale.processing_vehicle is None and stale.state == "CREATED"
            return result

        svc.reconcile = AsyncMock(side_effect=observe_after_snapshot)
        async with asyncio.timeout(10):
            result = await svc.apply_reconcile(site.id, replays={"Late": recovery_token(stale)})
        assert result["replayed_count"] == 0 and not kernel.orders and not kernel.triggered
        await session.refresh(stale)
        assert stale.processing_vehicle == "V1" and stale.state == "DISPATCHED"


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
