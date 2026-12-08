"""告警服务测试：去重 upsert / ack / resolve / 滞留联动。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Alarm, Site
from app.application.alarms.service import AlarmService
from app.application.orders.sync import scan_stalled_orders


class FakeKernel:
    def __init__(self, orders):
        self.orders = orders

    async def list_transport_orders(self):
        return list(self.orders)

    async def withdraw_order(self, name, immediate=False):
        self.orders = [o for o in self.orders if o["name"] != name]


async def setup(session: AsyncSession) -> Site:
    site = Site(id=uuid.uuid4(), code="site-001", name="S")
    session.add(site)
    await session.commit()
    return site


async def test_upsert_dedup(session: AsyncSession) -> None:
    site = await setup(session)
    svc = AlarmService(session)
    a1 = await svc.upsert(site.id, source="bff", code="order.stalled",
                          title="t1", dedup_key="O1", commit=True)
    a2 = await svc.upsert(site.id, source="bff", code="order.stalled",
                          title="t2", dedup_key="O1", commit=True)
    assert a1.id == a2.id  # 去重：同一告警只留一条
    rows = (await session.execute(select(Alarm))).scalars().all()
    assert len(rows) == 1
    assert rows[0].title == "t2"  # 更新标题


async def test_ack_and_resolve(session: AsyncSession) -> None:
    site = await setup(session)
    svc = AlarmService(session)
    alarm = await svc.upsert(site.id, source="bff", code="x", title="t",
                             dedup_key="k", commit=True)
    assert (await svc.ack(alarm.id, uuid.uuid4())).status == "acked"
    # 再确认 → 409（服务返回 None）
    assert await svc.ack(alarm.id, uuid.uuid4()) is None

    alarm2 = await svc.upsert(site.id, source="bff", code="x", title="t2",
                              dedup_key="k2", commit=True)
    n = await svc.resolve(site.id, source="bff", code="x", dedup_key="k2", commit=True)
    assert n == 1
    assert (await session.get(Alarm, alarm2.id)).status == "resolved"


async def test_stalled_order_creates_alarm(session: AsyncSession) -> None:
    await setup(session)
    kernel = FakeKernel(
        [
            {
                "name": "O-STALL",
                "state": "BEING_PROCESSED",
                "creationTime": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
            }
        ]
    )
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found
    alarms = (await session.execute(select(Alarm))).scalars().all()
    assert any(a.code == "order.stalled" for a in alarms)

    # 告警聚合：同步写入了 outbox（断网不丢，随心跳冲刷到中心）
    from app.adapters.persistence.models import SyncOutbox

    outbox = (await session.execute(select(SyncOutbox))).scalars().all()
    assert any(e.type == "alarm" for e in outbox)


async def test_stall_resolved_clears_alarm(session: AsyncSession) -> None:
    site = await setup(session)
    svc = AlarmService(session)
    await svc.upsert(site.id, source="bff", code="order.stalled", title="t",
                     dedup_key="O-OLD", commit=True)
    # kernel 里已无滞留订单
    found = await scan_stalled_orders(session, FakeKernel([]), threshold_s=300, auto_withdraw=False)
    assert found == []
    rows = (await session.execute(select(Alarm))).scalars().all()
    assert rows[0].status == "resolved"


async def test_ack_is_stable_when_same_alarm_reappears(session: AsyncSession) -> None:
    site = await setup(session)
    svc = AlarmService(session)

    alarm = await svc.upsert(
        site.id, source="bff", code="x", title="t", dedup_key="k", commit=True
    )
    assert (await svc.ack(alarm.id, uuid.uuid4())).status == "acked"

    # 下一轮扫描不应把 acked 告警重新变成一条新的 open
    same = await svc.upsert(
        site.id, source="bff", code="x", title="t2", dedup_key="k", commit=True
    )
    rows = (await session.execute(select(Alarm))).scalars().all()
    assert same.id == alarm.id
    assert len(rows) == 1
    assert rows[0].status == "acked"
    assert rows[0].title == "t2"


async def test_resolve_closes_acked_alarm(session: AsyncSession) -> None:
    site = await setup(session)
    svc = AlarmService(session)
    alarm = await svc.upsert(
        site.id, source="bff", code="x", title="t", dedup_key="k", commit=True
    )
    await svc.ack(alarm.id, uuid.uuid4())

    n = await svc.resolve(site.id, source="bff", code="x", dedup_key="k", commit=True)

    assert n == 1
    await session.refresh(alarm)
    assert alarm.status == "resolved"
