"""订单滞留检测测试：BEING_PROCESSED 超阈值 → 事件+审计；可选自动撤单。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.persistence.models import Alarm, AuditLog, OrderEvent, Site, SyncOutbox
from app.application.alarms.service import AlarmService
from app.application.audit.service import AuditService
from app.application.orders.service import OrderLedgerService
from app.application.orders.sync import scan_stalled_orders


class FakeKernel:
    def __init__(self, orders):
        self.orders = orders
        self.withdrawn: list[str] = []

    async def list_transport_orders(self):
        return list(self.orders)

    async def withdraw_order(self, name, immediate=False):
        self.withdrawn.append(name)
        self.orders = [o for o in self.orders if o["name"] != name]


def stale_order(name: str, state="BEING_PROCESSED", minutes_old=10) -> dict:
    started = (datetime.now(UTC) - timedelta(minutes=minutes_old)).isoformat()
    return {
        "name": name,
        "state": state,
        "creationTime": started,
        "history": {"entries": [
            {"eventCode": "tcs:history:orderAssignedToVehicle", "timestamp": started}
        ]},
    }


async def setup(session: AsyncSession) -> Site:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    session.add(site)
    await session.commit()
    return site


async def assert_stalls(session: AsyncSession, count: int, reports: list[str]) -> None:
    assert await session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == "order.stalled")
    ) == count
    assert await session.scalar(
        select(func.count()).select_from(OrderEvent).where(OrderEvent.event_type == "stalled")
    ) == count
    rows = await session.scalars(select(SyncOutbox).order_by(SyncOutbox.seq))
    assert [row.payload["op"] for row in rows] == reports


async def test_scan_flags_stalled(session: AsyncSession) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel([]))
    ledger, _ = await svc.record_order(site.id, "O-STALL", {})

    kernel = FakeKernel([stale_order("O-STALL")])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found and found[0]["order"] == "O-STALL"

    # 审计留痕
    rows = (
        await session.execute(select(AuditLog).where(AuditLog.action == "order.stalled"))
    ).scalars().all()
    assert len(rows) == 1 and rows[0].target_id == "O-STALL"


@pytest.mark.parametrize("code", ["orderAssignedToVehicle", "orderFinishedDriveOrder"])
async def test_recent_kernel_progress_prevents_auto_withdraw_after_a_long_queue(
    session: AsyncSession, code: str,
) -> None:
    site = await setup(session)
    await OrderLedgerService(session).record_order(site.id, "queued", {})
    order = stale_order("queued", minutes_old=30)
    entries = order["history"]["entries"]
    now = datetime.now(UTC)
    recent = {
        "eventCode": f"tcs:history:{code}",
        "timestamp": (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
    }
    # Neither the order of entries nor unrelated or malformed events should matter.
    entries[:0] = [
        recent, None, {**recent, "timestamp": "invalid"},
        {**recent, "eventCode": "tcs:history:orderDispatchingDeferred"},
    ]
    kernel = FakeKernel([order])
    assert await scan_stalled_orders(session, kernel, 300, True) == []
    assert not kernel.withdrawn
    await assert_stalls(session, 0, [])
    recent["timestamp"] = (now - timedelta(minutes=6)).isoformat()
    assert await scan_stalled_orders(session, kernel, 300, True)
    assert kernel.withdrawn == ["queued"]


async def test_missing_assignment_history_starts_timer_only_once(session: AsyncSession) -> None:
    site = await setup(session)
    row, _ = await OrderLedgerService(session).record_order(site.id, "queued", {})
    order = stale_order("queued", minutes_old=60)
    order.pop("history")
    order["processingVehicle"] = "V1"
    kernel = FakeKernel([order])
    assert await scan_stalled_orders(session, kernel, 300, True) == []
    assert row.processing_vehicle == "V1" and row.execution_seen_at is not None
    assert not kernel.withdrawn
    row.execution_seen_at = datetime.now(UTC) - timedelta(minutes=6)
    await session.commit()
    assert await scan_stalled_orders(session, kernel, 300, True)
    assert kernel.withdrawn == ["queued"]


async def test_repeat_scans_preserve_ack_across_sessions(
    session_factory: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    kernel = FakeKernel([stale_order("O-STALL")])
    async with session_factory() as session:
        site = await setup(session)
        await OrderLedgerService(session).record_order(site.id, "O-STALL", {})
        found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
        alarm = (await session.scalars(select(Alarm))).one()
        await AlarmService(session).ack(alarm.id, uuid.uuid4())
    async with session_factory() as session:
        for _ in range(3):
            assert await scan_stalled_orders(session, kernel, 300, False) == found
        assert (await session.scalars(select(Alarm))).one().status == "acked"
        await assert_stalls(session, 1, ["upsert"])
        assert sum(r.name == "rcsweb.order_sync" for r in caplog.records) == 1


async def test_concurrent_scans_report_a_stall_once(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    kernel = FakeKernel([stale_order("O-STALL")])
    async with pg_session_factory() as session:
        site = await setup(session)
        await OrderLedgerService(session).record_order(site.id, "O-STALL", {})

    async def scan():
        async with pg_session_factory() as session:
            return await scan_stalled_orders(session, kernel, 300, False)

    first, second = await asyncio.gather(scan(), scan())
    assert first == second == [{"order": "O-STALL", "state": "BEING_PROCESSED"}]
    async with pg_session_factory() as session:
        await assert_stalls(session, 1, ["upsert"])


@pytest.mark.parametrize("scan_during_recovery", [True, False])
async def test_progress_then_second_stall(
    session: AsyncSession, scan_during_recovery: bool
) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session)
    ledger, _ = await svc.record_order(site.id, "O-STALL", {})
    kernel = FakeKernel([stale_order("O-STALL")])
    await scan_stalled_orders(session, kernel, 300, False)
    alarm = (await session.scalars(select(Alarm))).one()
    alarm.created_at -= timedelta(minutes=8)
    await svc.sync_state(ledger.id, "BEING_PROCESSED")
    if scan_during_recovery:
        assert await scan_stalled_orders(session, kernel, 300, False) == []
        await assert_stalls(session, 1, ["upsert", "resolve"])

    change = (await session.scalars(
        select(OrderEvent).where(OrderEvent.event_type == "state_changed")
    )).one()
    change.occurred_at -= timedelta(minutes=6)
    await session.commit()
    for _ in range(2):
        assert await scan_stalled_orders(session, kernel, 300, False)
    await assert_stalls(session, 2, ["upsert", "resolve", "upsert"])
    statuses = await session.scalars(select(Alarm.status).order_by(Alarm.created_at))
    assert list(statuses) == ["resolved", "open"]


async def test_reopening_a_stall_commits_resolution_and_new_report_together(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session)
    ledger, _ = await svc.record_order(site.id, "O-STALL", {})
    kernel = FakeKernel([stale_order("O-STALL")])
    await scan_stalled_orders(session, kernel, 300, False)
    await svc.sync_state(ledger.id, "BEING_PROCESSED")

    async def fail_audit(*args, **kwargs):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(AuditService, "record", fail_audit)
    with pytest.raises(RuntimeError, match="audit failed"):
        await scan_stalled_orders(session, kernel, 0, False)
    await session.rollback()
    assert (await session.scalars(select(Alarm))).one().status == "open"
    await assert_stalls(session, 1, ["upsert"])


async def test_scan_ignores_fresh_orders(session: AsyncSession) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel([]))
    await svc.record_order(site.id, "O-FRESH", {})

    kernel = FakeKernel([stale_order("O-FRESH", minutes_old=1)])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found == []


async def test_auto_withdraw(session: AsyncSession) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel([]))
    await svc.record_order(site.id, "O-WD", {})

    kernel = FakeKernel([stale_order("O-WD")])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=True)
    assert found
    assert kernel.withdrawn == ["O-WD"]


async def test_enabling_auto_withdraw_still_handles_an_open_stall(session: AsyncSession) -> None:
    site = await setup(session)
    await OrderLedgerService(session).record_order(site.id, "O-WD", {})
    kernel = FakeKernel([stale_order("O-WD")])
    await scan_stalled_orders(session, kernel, 300, False)
    await scan_stalled_orders(session, kernel, 300, True)
    assert kernel.withdrawn == ["O-WD"]
    assert (await session.scalars(select(Alarm))).one().severity == "critical"
    await assert_stalls(session, 1, ["upsert", "upsert"])
    for _ in range(2):
        assert await scan_stalled_orders(session, kernel, 300, True) == []
    await assert_stalls(session, 1, ["upsert", "upsert", "resolve"])


async def test_audit_without_ledger(session: AsyncSession) -> None:
    """无账本记录（kernel API 直接建的订单）也要留审计（settings.site_id 兜底）。"""
    site = await setup(session)

    # 让站点编码与配置一致（get_settings().site_id 默认 site-001）
    site.code = "site-001"
    await session.commit()

    kernel = FakeKernel([stale_order("O-NOLEDGER")])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found
    assert await scan_stalled_orders(session, kernel, 300, False) == found
    kernel.orders[0]["state"] = "TRAVELLING"
    await scan_stalled_orders(session, kernel, 300, False)
    assert (await session.scalars(select(Alarm))).one().detail["kernel_state"] == "TRAVELLING"

    rows = (
        await session.execute(select(AuditLog).where(AuditLog.action == "order.stalled"))
    ).scalars().all()
    assert [r.target_id for r in rows] == ["O-NOLEDGER"]
    assert (await session.scalars(select(SyncOutbox))).one().payload["op"] == "upsert"


async def test_recovery_ignores_alarm_list_page_limit_and_other_sources(
    session: AsyncSession,
) -> None:
    site = await setup(session)
    await scan_stalled_orders(session, FakeKernel([stale_order("O-OLD")]), 300, False)
    session.add_all(
        Alarm(site_id=site.id, source="agent", code="order.stalled", title="t", dedup_key=str(i))
        for i in range(500)
    )
    await session.commit()
    await scan_stalled_orders(session, FakeKernel([]), 300, False)
    resolved = await session.scalars(select(Alarm).where(Alarm.status == "resolved"))
    assert [a.dedup_key for a in resolved] == ["O-OLD"]
    outbox = await session.scalars(select(SyncOutbox).order_by(SyncOutbox.seq))
    assert [e.payload["op"] for e in outbox] == ["upsert", "resolve"]
